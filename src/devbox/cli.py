import argparse
import contextlib
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from importlib import resources
from pathlib import Path

from devbox import (DevboxError, admin, autostop, billing, config, costs, databases, db, envsecrets, hosts, incus,
                    previews, providers, startup, watch)
from devbox.providers.hetzner import filter_offers
from devbox.remote import PULL_PRUNE, Remote, git_files, git_ignored, to_script, validate_proc


EXIT_TIMEOUT = 124
SSH_PROVIDER = "ssh"
# Server statuses (Hetzner's, reported by every provider) in which nothing runs on the server.
POWERED_DOWN = ("off", "stopping")
# Using the server again cancels a `pause/down --at-hour-end`; looking at it doesn't.
CANCELS_STOP = {"up", "sync", "exec", "exec_detach", "touch", "expose", "forward", "db_restore", "ssh"}
DEFAULT_WAIT_TIMEOUT = "2m"
PUBLISH_MIN_SECONDS = 90  # publishing the base image needs about 30 s; leave room for the rest of `up`


class Context:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self._cfg = None
        self._conn = None
        self._providers: dict[str, providers.Provider] = {}
        self._snapshot_price = None
        self._ipv4_prices = None
        self.snapshot_orphans: list[dict] = []
        self.foreign_servers: list[dict] = []
        self._check_interval = None

    @property
    def cfg(self) -> config.Config:
        if self._cfg is None:
            self._cfg = config.load()
        return self._cfg

    @property
    def conn(self):
        if self._conn is None:
            self._conn = db.connect(self.cfg.db_path)
        return self._conn

    def provider_named(self, name: str) -> "providers.Provider":
        if name not in self._providers:
            provider = providers.get(name, self.cfg)
            if name == SSH_PROVIDER:
                provider._conn_factory = lambda: self.conn  # one registry connection per command
            self._providers[name] = provider
        return self._providers[name]

    @property
    def provider(self) -> "providers.Provider":
        """The provider new servers are created at."""
        return self.provider_named(providers.DEFAULT)

    def provider_for(self, server) -> "providers.Provider":
        """The provider a registered server or snapshot belongs to."""
        return self.provider_named(server["provider"])

    @property
    def hcloud(self) -> "providers.Provider":
        """Back-compat alias for the Hetzner provider."""
        return self.provider_named("hetzner")

    def is_workspace(self, server) -> bool:
        """Is this server a container on an own host (not a machine devbox manages)?"""
        return providers.capabilities(server["provider"]).workspaces

    @property
    def ssh(self) -> "providers.SshProvider":
        return self.provider_named(SSH_PROVIDER)

    def incus(self, host: "hosts.Host") -> "incus.Incus":
        return incus.Incus(self.ssh.shell(host), self.cfg.get_controller_id())

    def known_hosts(self, server) -> Path:
        path = self.cfg.state_dir / "known_hosts" / f"{server['project']}-{server['provider_id']}"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def manifest(self, project: str) -> Path:
        """Files synced to the project's server (kept across pause/resume)."""
        return self.cfg.state_dir / "manifests" / f"{project}.json"

    def remote(self, server) -> Remote:
        known_hosts = self.known_hosts(server)
        if server["host_key"]:
            known_hosts.write_text(f"{server['ip']} {server['host_key']}\n")
        jump = self.ssh.host(server["host"]).jump(self.cfg.state_dir) if self.is_workspace(server) else None
        return Remote(server["ip"], self.cfg.ssh_key, known_hosts, pinned=bool(server["host_key"]), jump=jump)

    def running_server(self, project: str):
        db.require_project(self.conn, project)
        server = db.active_server(self.conn, project)
        if server is None:
            raise DevboxError(f"project '{project}' has no server; start one with `devbox up {project}`")
        if server["status"] != "running":
            if server["setup_error"]:
                raise DevboxError(
                    f"setup of the server for '{project}' failed at {server['setup_stage']}; "
                    f"`devbox up {project}` retries it, `devbox down {project}` deletes it"
                )
            raise DevboxError(f"server for '{project}' is still being set up; run `devbox up {project}` again")
        if server["power"] in POWERED_DOWN and self.is_workspace(server):
            raise DevboxError(f"the workspace for '{project}' is paused; `devbox up {project}` starts it again")
        if server["power"] in POWERED_DOWN:
            raise DevboxError(
                f"the server for '{project}' is powered off (and still billed); "
                f"`devbox up {project}` powers it on, `devbox pause {project}` or `devbox down {project}` removes it"
            )
        return server

    def reconcile(self) -> list[dict]:
        # One provider listing: this controller's servers are reconciled; other
        # controllers' servers are only kept for reporting, never adopted.
        if self.hosts_only():
            return []  # only own hosts are in use: nothing to ask Hetzner about
        provider = self.provider
        everything = provider.list_all_servers()
        mine = [s for s in everything if s["controller"] in (None, provider.controller_id)]
        self.foreign_servers = [s for s in everything if s["controller"] not in (None, provider.controller_id)]
        orphans = db.reconcile(self.conn, mine, provider.name)
        self.snapshot_orphans = (
            db.reconcile_snapshots(self.conn, provider.list_snapshots(), provider.name)
            if provider.capabilities.has_snapshots else []
        )
        self.fill_missing_prices()
        return orphans

    def hosts_only(self) -> bool:
        """Own hosts are registered and there is no Hetzner token: nothing to ask Hetzner about."""
        try:
            token = self.cfg.hcloud_token()
        except DevboxError:
            return False  # an unreadable token file is reported by the first Hetzner call
        return not token and bool(db.list_hosts(self.conn))

    def reconcile_host(self, host_name: str, locked: bool = False) -> list[str]:
        """Bring the registry's workspaces on one host in line with its containers.

        Returns notes. A host that cannot be reached leaves the registry as it is. `locked`: the caller does
        not hold the state lock, so the registry part takes it (briefly; the host is asked before).
        """
        notes = []
        if not db.servers_on_host(self.conn, host_name):
            return notes
        try:
            host = self.ssh.host(host_name)
            live = {c["name"]: c for c in self.incus(host).list_workspaces()}
        except DevboxError as e:
            return [f"host {host_name} could not be checked: {e}"]
        with self.lock() if locked else contextlib.nullcontext():
            self._apply_host_state(host_name, live, notes)
        return notes

    def _apply_host_state(self, host_name: str, live: dict, notes: list[str]) -> None:
        for row_ in db.servers_on_host(self.conn, host_name):
            container = live.get(row_["provider_id"])
            if container is None:
                if row_["status"] == "running":
                    db.mark_deleted(self.conn, row_["id"])
                    notes.append(f"workspace {row_['provider_id']} no longer exists on host {host_name}; "
                                 f"forgot it (`devbox up {row_['project']} --host {host_name}` creates a new one)")
                continue
            changes = {"power": "off" if container.get("status") == "Stopped" else "running"}
            ip = incus.Incus.ipv4(container)
            if ip and ip != row_["ip"]:
                changes["ip"] = ip
            db.update_server(self.conn, row_["id"], **changes)

    def snapshot_price(self) -> float | None:
        if self._snapshot_price is None:
            self._snapshot_price = (
                self.provider.snapshot_price_per_gb_month() or self.cfg.snapshot_price_per_gb_month
            )
        return self._snapshot_price

    def ipv4_price(self, location: str | None) -> tuple[float | None, float | None]:
        """(hourly, monthly) price of a primary IPv4 in `location`, or the config fallback."""
        if self._ipv4_prices is None:
            self._ipv4_prices = self.provider.ipv4_prices()
        hourly, monthly = self._ipv4_prices.get(location or "", (None, None))
        if hourly is None and self.cfg.ipv4_price_monthly is not None:
            monthly = self.cfg.ipv4_price_monthly
            hourly = monthly / costs.HOURS_PER_MONTH
        return hourly, monthly

    def bills(self, row) -> bool:
        """Does the provider of this server or snapshot charge for it?"""
        return providers.capabilities(row["provider"]).has_billing

    def cost_items(self, project: str | None = None) -> list[dict]:
        """Servers and snapshots, ready for `costs.summarize`."""
        # Providers that do not bill (own hardware) have nothing to count.
        items = [costs.server_item(s) for s in db.all_servers(self.conn, project) if self.bills(s)]
        items += [costs.snapshot_item(s) for s in db.snapshots(self.conn, project, include_deleted=True) if self.bills(s)]
        return items

    def fill_missing_prices(self) -> None:
        """Servers and snapshots adopted by reconcile (or saved without a price) get today's price.

        Servers and snapshots are handled independently, so a snapshot is
        priced even when no server needs a price.
        """
        missing = [s for s in db.servers_missing_price(self.conn)
                   if s["status"] != "deleted" and s["provider"] == self.provider.name]
        if missing and self.provider.capabilities.has_offers:
            try:
                offers = self.provider.offers()
            except DevboxError:
                offers = []
            prices = {(o["type"], o["location"]): o for o in offers}
            for s in missing:
                o = prices.get((s["server_type"], s["location"]))
                if o:
                    db.update_server(
                        self.conn, s["id"], price_hourly=o["price_hourly"], price_monthly=o["price_monthly"]
                    )
        for s in db.servers_missing_ipv4_price(self.conn):
            if not self.bills(s):
                continue
            hourly, monthly = self.ipv4_price(s["location"])
            if hourly is None:
                continue
            db.update_server(self.conn, s["id"], ipv4_price_hourly=hourly, ipv4_price_monthly=monthly)
        unpriced = [snap for snap in db.snapshots(self.conn) if snap["price_per_gb_month"] is None]
        if unpriced:
            price = self.snapshot_price()
            if price is not None:
                for snap in unpriced:
                    db.update_snapshot(self.conn, snap["id"], price_per_gb_month=price)

    def event(self, server, kind: str) -> None:
        reused = kind in CANCELS_STOP and self.reuses_paid_hour(server)
        db.add_event(self.conn, server["project"], server["id"], kind)
        if kind in CANCELS_STOP and db.cancel_stop(self.conn, server["id"]):
            reused = True
        if reused:
            db.add_event(self.conn, server["project"], server["id"], "reuse")

    def reuses_paid_hour(self, server) -> bool:
        """Is this use of an `hour-end` server one that, without hour-end, would have
        needed a new server: used before, then idle for at least min_idle?"""
        project = db.get_project(self.conn, server["project"])
        if project is None or project_idle_timeout(self, project)[1] != config.HOUR_END:
            return False
        if not db.has_events(self.conn, server["id"], CANCELS_STOP):
            return False
        idle = datetime.now(timezone.utc) - db.last_activity(self.conn, server)
        return idle >= config.parse_duration(self.cfg.min_idle)

    def check_interval(self) -> int:
        """Minutes between scheduled idle-checks for this config."""
        if self._check_interval is None:
            self._check_interval = autostop.check_interval()
        return self._check_interval

    @contextlib.contextmanager
    def lock(self):
        """The state lock: one holder at a time for registry writes and for commands that change servers.

        Never nested in one process, and never held across a workspace startup: `up` of a workspace holds
        only its project lock for that long and takes this lock for short registry sections.
        """
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        with open(self.cfg.state_dir / "lock", "w") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("waiting for another devbox command to finish...", file=sys.stderr)
                fcntl.flock(f, fcntl.LOCK_EX)
            yield

    @contextlib.contextmanager
    def project_lock(self, name: str):
        """Exclusive per project: `up`, `pause` and `down` of one project take turns; other projects don't wait.

        Lock order: project lock(s) first, then the state lock.
        """
        with file_lock(self.cfg.state_dir / "locks" / f"project-{name}.lock",
                       f"waiting for another devbox command on {name} to finish..."):
            yield

    @contextlib.contextmanager
    def base_image_lock(self, host_name: str, deadline: "startup.Deadline", stage: str, say):
        """One workspace at a time builds a host's base image; the others wait and then start from it."""
        path = self.cfg.state_dir / "locks" / f"base-image-{host_name}.lock"
        with file_lock(path, f"another workspace is building the base image on host {host_name}; waiting for it "
                             "(this workspace then starts from the cached image)...", deadline=deadline,
                       stage=stage, say=say):
            yield


@contextlib.contextmanager
def file_lock(path: Path, waiting: str, deadline: "startup.Deadline | None" = None, stage: str = "create", say=None):
    """flock `path`. With a deadline the wait stops when it runs out; `say` shows the waiting message."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            (say or (lambda m: print(m, file=sys.stderr)))(waiting)
            if deadline is None:
                fcntl.flock(f, fcntl.LOCK_EX)
            else:
                while True:
                    deadline.check(stage)
                    try:
                        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(0.5)
        yield


def emit(args, data, text: str | None = None) -> None:
    if args.json:
        print(json.dumps(data, indent=2, default=str))
    elif text is not None:
        print(text)


def row(r) -> dict | None:
    return db.row_dict(r) if r is not None else None


def local_time(ts: str) -> str:
    return datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%d %H:%M")


def clock(ts: str) -> str:
    return datetime.fromisoformat(ts).astimezone().strftime("%H:%M")


def uptime(created_at: str | None) -> str | None:
    if not created_at:
        return None
    started = costs.parse_ts(created_at)
    return costs.duration((datetime.now(timezone.utc) - started).total_seconds())


def server_state(server) -> str:
    if server["power"] in POWERED_DOWN:
        return "powered off"
    if server["status"] == "creating" and server["setup_error"]:
        return f"setup failed at {server['setup_stage']}"
    return server["status"]


def cost_line(usage: dict, server) -> str:
    rate = f"€{server['price_hourly']:.4f}/h" if server["price_hourly"] is not None else "price unknown"
    return f"{costs.money(usage['cost'])} so far ({usage['billed_hours']} billed h at {rate})"


# Projects


def cmd_project_add(ctx: Context) -> int:
    path = Path(ctx.args.path).expanduser().resolve()
    if not path.is_dir():
        raise DevboxError(f"{path} is not a directory")
    db.add_project(ctx.conn, ctx.args.name, str(path))
    emit(ctx.args, {"name": ctx.args.name, "path": str(path)}, f"added {ctx.args.name} ({path})")
    return 0


def cmd_project_list(ctx: Context) -> int:
    projects = []
    for p in db.list_projects(ctx.conn):
        server = db.active_server(ctx.conn, p["name"])
        projects.append({
            "name": p["name"],
            "path": p["path"],
            "has_notes": bool(p["notes"].strip()),
            "server": server["status"] if server else None,
        })
    lines = [
        f"{p['name']:<20} {p['server'] or '-':<10} {'notes' if p['has_notes'] else 'no notes':<9} {p['path']}"
        for p in projects
    ]
    emit(ctx.args, projects, "\n".join(lines) or "no projects")
    return 0


def cmd_project_notes(ctx: Context) -> int:
    name = ctx.args.name
    if ctx.args.set is not None or ctx.args.set_file is not None:
        if ctx.args.set_file == "-":
            notes = sys.stdin.read()
        elif ctx.args.set_file is not None:
            notes = Path(ctx.args.set_file).read_text()
        else:
            notes = ctx.args.set
        db.set_notes(ctx.conn, name, notes.strip() + "\n")
        emit(ctx.args, {"name": name, "updated": True}, f"notes for {name} updated")
        return 0

    project = db.require_project(ctx.conn, name)
    notes = project["notes"]
    emit(
        ctx.args,
        {"name": name, "notes": notes, "updated_at": project["updated_at"]},
        notes.rstrip() or f"no notes for {name}",
    )
    return 0


def cmd_project_set(ctx: Context) -> int:
    name = ctx.args.name
    db.require_project(ctx.conn, name)
    value = ctx.args.idle_timeout
    if value is not None:
        if value == "default":
            value = None
        elif config.parse_idle_timeout(value) == config.HOUR_END:
            value = config.HOUR_END
        else:
            config.parse_idle_timeout(value)
        db.set_idle_timeout(ctx.conn, name, value)
    value = ctx.args.startup_timeout
    if value is not None:
        if value == "default":
            value = None
        elif config.parse_duration(value) is None:
            raise DevboxError("the startup timeout can't be off")
        db.set_startup_timeout(ctx.conn, name, value)
    project = db.require_project(ctx.conn, name)
    idle = project["idle_timeout"] or f"{ctx.cfg.idle_timeout} (default)"
    start = project["startup_timeout"] or f"{ctx.cfg.startup_timeout} (default)"
    emit(
        ctx.args,
        {"name": name, "idle_timeout": project["idle_timeout"], "startup_timeout": project["startup_timeout"]},
        f"{name}: idle timeout {idle}, startup timeout {start}",
    )
    return 0


def cmd_project_remove(ctx: Context) -> int:
    db.remove_project(ctx.conn, ctx.args.name)
    envsecrets.SecretStore(config.config_dir(), ctx.args.name).delete_all()
    previews.forget_credentials(ctx.cfg.state_dir, ctx.args.name)
    text = f"removed {ctx.args.name}"
    if ctx.cfg.preview_domain:
        text += "; `devbox cleanup` lists its Cloudflare preview tunnel and DNS records, if it had any"
    emit(ctx.args, {"name": ctx.args.name, "removed": True}, text)
    return 0


# Servers


def generate_host_key() -> tuple[str, str]:
    """A fresh ed25519 host key for a new server: (private key, public key without comment)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "host"
        proc = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "devbox-host", "-f", str(path)],
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise DevboxError(f"ssh-keygen failed: {proc.stderr.strip()}")
        public = " ".join(path.with_suffix(".pub").read_text().split()[:2])
        return path.read_text(), public


def with_host_key(user_data: str, private: str, public: str) -> str:
    """cloud-init installs this host key (on fresh and restored servers), so devbox
    knows it before the first connection instead of trusting whatever answers."""
    indented = "".join(f"    {line}\n" for line in private.strip().splitlines())
    return (user_data.rstrip("\n") + "\n\nssh_deletekeys: true\nssh_keys:\n  ed25519_private: |\n"
            + indented + f"  ed25519_public: {public}\n")


def ensure_local_ssh_key(key: Path) -> str:
    pub = key.with_name(key.name + ".pub")
    if not key.exists():
        key.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "devbox", "-f", str(key)],
            check=True,
        )
    return pub.read_text().strip()


def resolve_ssh_allow(entries: list[str]) -> list[str]:
    cidrs = []
    for entry in entries:
        if entry == "auto":
            try:
                with urllib.request.urlopen("https://api.ipify.org", timeout=10) as resp:
                    ip = resp.read().decode().strip()
            except OSError as e:
                raise DevboxError(f"could not detect this host's public IP (set ssh_allow in config): {e}")
            cidrs.append(f"{ip}/32")
        else:
            cidrs.append(entry)
    return cidrs


def describe_offer(o: dict) -> str:
    where = ", ".join(x for x in (o["city"], o["country"]) if x)
    price = f"€{o['price_monthly']:.2f}/mo" if o["price_monthly"] is not None else "price ?"
    return (
        f"{o['type']} in {o['location']} ({where}): {o['cores']} vCPU, {o['memory_gb']:g} GB RAM, "
        f"{o['disk_gb']} GB disk, {o['architecture']}, {price}"
    )


def choose_offer(ctx: Context, project: str, snapshot=None) -> dict:
    """Pick the offer for a new server.

    Order: --type/--location, then config defaults, then the project's last
    server. When restoring a snapshot, the server must have the same
    architecture and at least the snapshot's disk size.
    """
    server_type = ctx.args.type or ctx.cfg.server_type
    location = ctx.args.location or ctx.cfg.location
    source = "requested" if (ctx.args.type or ctx.args.location) else "config default"
    if not server_type and not location:
        last = db.last_server(ctx.conn, project)
        if last and last["server_type"] and last["location"]:
            server_type, location, source = last["server_type"], last["location"], "last used"
    if not server_type or not location:
        raise DevboxError(
            "no server chosen: run `devbox server-types` and pass --type and --location"
        )

    def fits(o: dict) -> bool:
        if snapshot is None:
            return True
        if snapshot["architecture"] and o["architecture"] != snapshot["architecture"]:
            return False
        return not (snapshot["disk_gb"] and (o["disk_gb"] or 0) < snapshot["disk_gb"])

    providers.require(ctx.provider, "can_create", "creating servers")
    offers = ctx.provider.offers()
    if not any(o["type"] == server_type for o in offers):
        raise DevboxError(f"unknown server type '{server_type}'; see `devbox server-types`")
    match = next((o for o in offers if o["type"] == server_type and o["location"] == location), None)
    if match and match["available"] is not False and fits(match):
        return {**match, "choice": source}

    if match is None:
        reason = f"{server_type} is not offered in {location}"
    elif not fits(match):
        reason = (
            f"{server_type} cannot hold the snapshot "
            f"({snapshot['architecture']}, {snapshot['disk_gb']} GB disk)"
        )
    else:
        reason = f"{server_type} is not available in {location}"
    wanted = match or next(o for o in offers if o["type"] == server_type)
    alternatives = [
        o for o in filter_offers(offers, min_cores=wanted["cores"], min_memory=wanted["memory_gb"])
        if fits(o)
    ]
    # Prefer the same region, then price.
    alternatives.sort(key=lambda o: o["network_zone"] != wanted["network_zone"])
    lines = [f"{reason} ({source}). Cheapest available alternatives:"]
    lines += [f"  {describe_offer(o)}" for o in alternatives[:5]] or ["  none found"]
    raise DevboxError("\n".join(lines))


def cmd_server_types(ctx: Context) -> int:
    a = ctx.args
    providers.require(ctx.provider, "has_offers", "listing server types")
    offers = filter_offers(
        ctx.provider.offers(),
        min_cores=a.min_cores,
        min_memory=a.min_memory,
        architecture=a.arch,
        location=a.location,
        network_zone=a.zone,
        include_unavailable=a.all,
    )
    lines = [
        f"{'TYPE':<8} {'LOC':<5} {'ZONE':<13} {'CPU':>3} {'RAM':>5} {'DISK':>5} {'ARCH':<5} {'€/MONTH':>8} {'€/HOUR':>7}  NOTE"
    ]
    for o in offers:
        note = []
        if o["available"] is False:
            note.append("unavailable")
        elif o["available"] is None:
            note.append("availability unknown")
        if o["recommended"]:
            note.append("recommended")
        monthly = f"{o['price_monthly']:.2f}" if o["price_monthly"] is not None else "?"
        hourly = f"{o['price_hourly']:.4f}" if o["price_hourly"] is not None else "?"
        lines.append(
            f"{o['type']:<8} {o['location']:<5} {o['network_zone'] or '?':<13} {o['cores']:>3} "
            f"{o['memory_gb']:>4g}G {o['disk_gb']:>4}G {o['architecture']:<5} {monthly:>8} {hourly:>7}  {', '.join(note)}"
        )
    emit(ctx.args, offers, "\n".join(lines) if offers else "no matching server types")
    return 0


# Budget


def month_spend(ctx: Context, project: str | None = None, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    return costs.summarize(ctx.cost_items(project), since=costs.month_start(now), now=now)


def budget_status(ctx: Context) -> dict | None:
    budget = ctx.cfg.monthly_budget
    if budget is None:
        return None
    month = month_spend(ctx)
    spent = month["total"]
    return {
        "budget": budget, "spent": spent, "left": round(budget - spent, 4), "action": ctx.cfg.budget_action,
        # Servers or snapshots this month whose price is unknown are not in `spent`.
        "unpriced": month["unknown_price"],
    }


def check_budget(ctx: Context) -> list[str]:
    """Warnings before creating a server; raises when the budget blocks it."""
    status = budget_status(ctx)
    if status is None:
        return []
    spent, budget = status["spent"], status["budget"]
    warnings = []
    if status["unpriced"]:
        warnings.append(
            f"{status['unpriced']} server(s)/snapshot(s) this month have no known price, so the budget check "
            f"is incomplete (spent so far is at least {costs.money(spent)})"
        )
    if spent >= budget:
        msg = f"this month's spending ({costs.money(spent)}) has reached the budget of {costs.money(budget)}"
        if status["action"] == "block" and not ctx.args.over_budget:
            raise DevboxError(f"{msg}; pass --over-budget to create a server anyway")
        return warnings + [msg]
    if spent >= 0.8 * budget:
        warnings.append(f"{costs.money(spent)} of the {costs.money(budget)} monthly budget is used")
    return warnings


# Server lifecycle


def startup_limit(ctx: Context, project) -> tuple[str, float]:
    """The startup deadline for `up`: --startup-timeout, then the project's, then the config's."""
    value = ctx.args.startup_timeout or project["startup_timeout"] or ctx.cfg.startup_timeout
    limit = config.parse_duration(value)
    if limit is None or limit.total_seconds() <= 0:
        raise DevboxError(f"invalid startup timeout '{value}': use a duration like 5m (it can't be off)")
    return value, limit.total_seconds()


def check_server_limit(ctx: Context, name: str, others: list[str]) -> None:
    """Refuse a new server when `max_servers` are already running, unless --additional."""
    limit = ctx.cfg.max_servers
    if limit is None or len(others) < limit or ctx.args.additional:
        return
    running = ", ".join(others)
    count = f"{len(others)} devbox server{'s are' if len(others) != 1 else ' is'} running ({running})"
    config_file = config.config_dir() / "config.toml"
    options = [
        {"action": "reuse",
         "text": f"run the work on a running server instead: `devbox exec {others[0]} -- ...` "
                 "(see `devbox status` for its load, memory and disk headroom)",
         "command": f"devbox exec {others[0]} -- ..."},
        {"action": "raise_limit",
         "text": f"allow more servers: set max_servers = {len(others) + 1} (or 0 for no limit) in {config_file}",
         "command": None},
        {"action": "additional",
         "text": f"start this one anyway, once: `devbox up {name} --additional`",
         "command": f"devbox up {name} --additional"},
    ]
    lines = [f"{count} and max_servers is {limit}, so `up` won't create a server for {name}. Options:"]
    lines += [f"  {i}. {o['text']}" for i, o in enumerate(options, 1)]
    lines.append(f"Each server is billed separately. If you are finished with {others[0]}, "
                 f"`devbox pause {others[0]}` frees its place and keeps it in a snapshot.")
    raise DevboxError("\n".join(lines), code="server_limit", details={
        "running": others, "max_servers": limit, "options": options,
    })


def cmd_up(ctx: Context) -> int:
    name = ctx.args.name
    project = db.require_project(ctx.conn, name)
    active = db.active_server(ctx.conn, name)
    if ctx.args.host or (active is not None and ctx.is_workspace(active)):
        return cmd_up_workspace(ctx, project, ctx.args.host)
    if ctx.args.cpus or ctx.args.memory or ctx.args.isolate is not None:
        raise DevboxError("--cpus, --memory and --isolate only apply to workspaces on your own hosts (`up NAME --host HOST`)")
    limit_label, limit = startup_limit(ctx, project)
    state = {"server_id": None, "created": False, "snapshot": None}
    # Hetzner servers keep one lock for the whole startup: max_servers and --additional count the servers that
    # exist, so two creations must not overlap.
    with ctx.project_lock(name), ctx.lock():
        deadline = startup.Deadline(limit)  # starts once this command holds the lock
        progress = startup.Progress(deadline)
        ctx.provider.deadline = deadline
        try:
            result = bring_up(ctx, project, deadline, progress, state)
        except (DevboxError, KeyboardInterrupt) as e:
            ctx.provider.deadline = None
            if isinstance(e, DevboxError) and not isinstance(e, (startup.StageTimeout, startup.StageFailed)) \
                    and state["server_id"] is None and progress.stage == "prepare":
                raise  # checks before anything was created: budget, server choice, ...
            raise startup_failure(ctx, e, state, deadline, progress, limit_label)
        finally:
            ctx.provider.deadline = None
    return report_up(ctx, result, deadline)


def bring_up(ctx: Context, project, deadline: "startup.Deadline", progress: "startup.Progress", state: dict) -> dict:
    """Every step of `up` under one deadline. Caller holds the lock."""
    name = project["name"]
    cfg = ctx.cfg
    offer = None
    snapshot = None
    warnings: list[str] = []
    other_servers: list[str] = []
    hc = ctx.provider

    hc.stage = "prepare"
    orphans = ctx.reconcile()
    server = db.active_server(ctx.conn, name)
    created = False

    if server is None:
        snapshot = None if ctx.args.fresh else db.latest_snapshot(ctx.conn, name)
        if snapshot is not None and (snapshot["provider"] != hc.name or not hc.capabilities.has_snapshots):
            snapshot = None  # an image can only be restored at the provider that made it
        if ctx.args.require_snapshot and snapshot is None:
            raise DevboxError(f"{name} has no snapshot to resume from; use `devbox up {name}`")
        # Own hardware is not billed and does not count towards max_servers.
        others = [s["project"] for s in db.active_servers(ctx.conn) if ctx.bills(s)]
        others += [o["name"] for o in orphans]
        check_server_limit(ctx, name, others)
        other_servers = others
        warnings += check_budget(ctx)
        offer = choose_offer(ctx, name, snapshot)
        public_key = ensure_local_ssh_key(cfg.ssh_key)
        access = hc.ensure_access(public_key, resolve_ssh_allow(cfg.ssh_allow))

        source = f" from snapshot {snapshot['image_id']}" if snapshot else ""
        hc.stage = "create"
        progress.step("create", f"Creating server: {describe_offer(offer)}{source}")
        host_private, host_key = generate_host_key()
        user_data = with_host_key(resources.files("devbox").joinpath("cloud-init.yaml").read_text(), host_private, host_key)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
            f.write(user_data)
            f.flush()
            info = hc.create_server(
                f"devbox-{name}", name, offer["type"],
                str(snapshot["image_id"]) if snapshot else cfg.image,
                offer["location"], Path(f.name),
                ssh_key_id=access.ssh_key_id, firewall_id=access.firewall_id,
            )
        if snapshot is None:
            # A clean server has none of the previously synced files.
            ctx.manifest(name).unlink(missing_ok=True)
        server_id = db.insert_server(
            ctx.conn, name, info["id"], "creating", power=info.get("status"),
            ip=info["ip"], server_type=info["server_type"] or offer["type"],
            location=info["location"] or offer["location"], created_at=info.get("created"),
            price_hourly=offer["price_hourly"], price_monthly=offer["price_monthly"],
            snapshot_id=snapshot["id"] if snapshot else None, provider=hc.name,
        )
        ipv4_hourly, ipv4_monthly = ctx.ipv4_price(info["location"] or offer["location"])
        db.update_server(ctx.conn, server_id, host_key=host_key,
                         ipv4_price_hourly=ipv4_hourly, ipv4_price_monthly=ipv4_monthly)
        state.update(server_id=server_id, created=True, snapshot=snapshot)
        server = db.get_server(ctx.conn, server_id)
        created = True
        progress.say(f"Server {server['provider_id']} created at {server['ip']}")
        ctx.event(server, "restore" if snapshot else "create")
    else:
        state["server_id"] = server["id"]
        if server["setup_error"]:
            progress.say(f"Retrying setup of server {server['provider_id']} (failed before at {server['setup_stage']})")

    powered_on = False
    if server["power"] in POWERED_DOWN:
        hc.stage = "power-on"
        progress.step("power-on", f"Powering on server {server['provider_id']}...")
        ctx.provider_for(server).poweron(server["provider_id"])
        powered_on = True

    remote = ctx.remote(server)
    secret_values = project_secret_values(name)
    remote.wait_ssh(deadline, progress)
    if server["status"] != "running" or powered_on:
        warnings += remote.wait_cloud_init(deadline, progress, secrets=secret_values)
        remote.verify_tools(deadline, progress)
    db.update_server(
        ctx.conn, server["id"], status="running", power="running",
        setup_stage=None, setup_error=None,
    )

    progress.step("sync", "Syncing code...")
    sync = remote.sync(project["path"], ctx.manifest(name), timeout=deadline.bound("sync", deadline.remaining()))
    if sync["warning"]:
        warnings.append(sync["warning"])
    cancelled_stop = db.get_server(ctx.conn, server["id"])["stop_action"]
    ctx.event(server, "up")
    ctx.event(server, "sync")
    progress.step("secrets", "Writing secrets...") if secret_store(ctx, name).load() else None
    deadline.check("secrets")
    secrets_written = push_secrets(ctx, server, name)
    preview_env = write_preview_env(ctx, server)
    progress.say("Ready")
    stages = progress.stage_seconds()
    if created:
        server_state = "restored" if snapshot else "new"
    elif powered_on:
        server_state = "powered-on"
    elif server["status"] != "running":  # setup is retried on a server that was just created
        server_state = "restored" if server["snapshot_id"] else "new"
    else:
        server_state = "running"
    if created or powered_on or server["status"] != "running":
        kind = ("restore" if snapshot else "create") if created else ("power-on" if powered_on else "retry")
        db.update_server(ctx.conn, server["id"], startup=json.dumps(
            {"kind": kind, "seconds": round(deadline.elapsed(), 1), "stages": stages}))
    return {
        "project": project,
        "server": db.active_server(ctx.conn, name),
        "created": created,
        "powered_on": powered_on,
        "snapshot": snapshot,
        "offer": offer,
        "warnings": warnings,
        "secrets_written": secrets_written,
        "cancelled_stop": cancelled_stop,
        "stages": stages,
        "preview_env": preview_env,
        "state": server_state,
        "other_servers": other_servers,
    }


def report_up(ctx: Context, r: dict, deadline: "startup.Deadline") -> int:
    project, server, snapshot, offer = r["project"], r["server"], r["snapshot"], r["offer"]
    name = project["name"]
    if project_idle_timeout(ctx, project)[1] is not None and not ctx.is_workspace(server):
        _, warning = idle_scheduler_warning(ctx)
        if warning:
            r["warnings"].append(warning)
    data = {
        "project": name,
        "created": r["created"],
        "restored_from_snapshot": row(snapshot) if r["created"] and snapshot else None,
        "secrets_written": r["secrets_written"],
        "server": row(server),
        "has_notes": bool(project["notes"].strip()),
        "offer": offer,
        "warnings": r["warnings"],
        "startup_seconds": round(deadline.elapsed(), 1),
        "stages": r["stages"],
        "preview_env": r["preview_env"],
        "cancelled_stop": r["cancelled_stop"],
        "other_servers": r["other_servers"],
        "next": up_guidance(ctx, name, project["notes"], server, r["state"]),
        **({"image_cache": r["image_cache"]} if "image_cache" in r else {}),
    }
    verb = "powered on" if r["powered_on"] else "reusing"
    if r["created"]:
        verb = "restored" if snapshot else "created"
    if ctx.is_workspace(server):
        verb = "started" if r["powered_on"] else ("created" if r["created"] else "reusing")
        text = [
            f"{name}: {verb} workspace {server['provider_id']} on host {server['host']} "
            f"({server['server_type']}) at {server['ip']}, code synced "
            f"in {startup.duration_label(deadline.elapsed())}",
        ]
    else:
        text = [
            f"{name}: {verb} server {server['provider_id']} "
            f"({server['server_type']} in {server['location']}) at {server['ip']}, code synced "
            f"in {startup.duration_label(deadline.elapsed())}",
        ]
    if offer:
        text.append(f"  {offer['choice']}: {describe_offer(offer)}")
    if r["created"] or r["powered_on"]:
        text.append("  startup: " + stage_summary(r["stages"]))
    if r.get("image_cache") in ("hit", "published"):
        text.append("  base image: " + ("started from the cached image of this host" if r["image_cache"] == "hit"
                                        else "published for later workspaces on this host"))
    if r["created"] and snapshot:
        text.append(f"  from snapshot taken {snapshot['created_at'][:16].replace('T', ' ')}")
    if r["cancelled_stop"]:
        text.append(f"  cancelled the {r['cancelled_stop']} planned for the end of the billing hour")
    if r["other_servers"]:
        text.append(f"  {len(r['other_servers']) + 1} servers running now (also {', '.join(r['other_servers'])}); "
                    "each is billed separately")
    if r["secrets_written"]:
        text.append("  secrets written to " + ", ".join(f"{f} ({n} keys)" for f, n in r["secrets_written"].items()))
    text += [f"warning: {w}" for w in r["warnings"]]
    text += guidance_lines(data["next"])
    emit(ctx.args, data, "\n".join(text))
    return 0


UP_STEPS = {
    "new": "new server, nothing installed: run the notes' new-server steps, then the every-start steps",
    "restored": "restored from a snapshot, installs, env files and data are back: run only the notes' "
                "every-start steps (background processes, expose)",
    "powered-on": "powered on, files, installs and data are there but processes and previews stopped: "
                  "run the notes' every-start steps",
    "running": "already running, nothing to start: check `devbox ps {name}` if something seems off",
}


def preview_command(project: str, p: dict, domain: str | None) -> str:
    parts = ["devbox expose", project, str(p["port"])]
    if p["name"] != previews.DEFAULT:
        parts += ["--name", p["name"]]
    if p["protected"]:
        parts.append("--protect")
    if p["kind"] == "quick" and domain:
        parts.append("--quick")
    return " ".join(parts)


def up_guidance(ctx: Context, name: str, notes: str, server, state: str) -> dict:
    """What the agent should do after `up` (`next` in `up --json`)."""
    steps = [UP_STEPS[state].format(name=name)]
    if not notes.strip():
        steps += [
            f"no notes for {name} yet: work out how it starts from the README, package.json scripts, "
            "compose files, Makefile, .env.example and version files (.nvmrc, .tool-versions, ...)",
            f"install with `devbox exec {name} -- ...`, start long-running things with "
            f"`devbox exec {name} --detach --name web -- ...`, then `devbox expose {name} PORT --wait-for /`",
            f"save what worked with `devbox project notes {name} --set-file -`: new-server steps, "
            "every-start steps, ports and gotchas, no secrets",
        ]
    if state == "running":
        before = []
    elif state == "powered-on":
        before = [preview_dict(r) for r in db.previews(ctx.conn, server["id"])]
    else:
        before = db.previews_before(ctx.conn, name)
    reopen = [
        {"name": p["name"], "port": p["port"], "kind": p["kind"], "protected": bool(p["protected"]),
         "command": preview_command(name, p, ctx.cfg.preview_domain)}
        for p in before
    ]
    if reopen:
        steps.append("once the app runs, open the previews it had again (add --wait-for PATH)")
    return {"state": state, "steps": steps, "previews": reopen, "notes": notes.strip() or None}


def guidance_lines(guidance: dict) -> list[str]:
    lines = [f"next: {s}" for s in guidance["steps"]]
    lines += [f"  {p['command']}" for p in guidance.get("previews", [])]
    if guidance.get("tell_user"):
        lines.append(f"tell the user: {guidance['tell_user']}")
    if guidance.get("notes"):
        lines.append("notes:")
        lines += [f"  {line}" if line else "" for line in guidance["notes"].splitlines()]
    return lines


def stage_summary(stages: dict) -> str:
    """`create 10s, ssh 21s, cloud-init 59s`, skipping stages under half a second."""
    return ", ".join(f"{s} {startup.duration_label(t)}" for s, t in stages.items() if t >= 0.5) or "under a second"


def project_secret_values(name: str) -> list[str]:
    files = envsecrets.SecretStore(config.config_dir(), name).load()
    return [v for values in files.values() for v in values.values()]


def startup_failure(ctx: Context, exc, state: dict, deadline, progress, limit_label: str) -> DevboxError:
    """Record a failed or interrupted `up`, collect diagnostics, optionally clean up, and explain."""
    interrupted = isinstance(exc, KeyboardInterrupt)
    timed_out = isinstance(exc, startup.StageTimeout)
    stage = getattr(exc, "stage", None) or progress.stage
    name = ctx.args.name
    reason = "interrupted (Ctrl-C)" if interrupted else str(exc)
    code = "interrupted" if interrupted else ("startup_timeout" if timed_out else "startup_failed")
    exit_code = startup.EXIT_INTERRUPTED if interrupted else (startup.EXIT_TIMEOUT if timed_out else 1)
    secret_values = project_secret_values(name)
    reason = startup.redact(reason, secret_values)

    server = db.get_server(ctx.conn, state["server_id"]) if state["server_id"] else None
    details = {
        "code": code,
        "stage": stage,
        "elapsed_seconds": round(deadline.elapsed(), 1),
        "limit_seconds": deadline.limit,
        "stages": progress.stage_seconds(),
        "project": name,
        "server_id": server["provider_id"] if server else None,
        "ip": server["ip"] if server else None,
        "server_retained": bool(server),
        "billable": bool(server),
        "remote_may_still_run": stage in ("cloud-init", "tools") and (timed_out or interrupted),
        "diagnostics": None,
        "cleanup": None,
    }

    if timed_out:
        headline = f"Startup timed out during {stage} after {startup.duration_label(deadline.elapsed())} (limit: {limit_label})"
    elif interrupted:
        headline = f"Startup interrupted during {stage} after {startup.duration_label(deadline.elapsed())}"
    else:
        headline = f"Startup failed during {stage} after {startup.duration_label(deadline.elapsed())}"
    lines = [headline, f"  reason: {reason}", "", f"Project: {name}"]

    if server is None:
        if stage == "create":
            lines += [
                "Server: unknown. The create request may still complete at Hetzner; "
                f"`devbox status` picks up a server created for {name} (it would be billed).",
            ]
            details["billable"] = None
        else:
            lines.append("Server: none was created")
        return DevboxError("\n".join(lines), code=code, exit_code=exit_code, details=details)

    remote = ctx.remote(server)
    diag_path = None
    try:
        text = remote.collect_diagnostics(timeout=15)
        diag_dir = ctx.cfg.state_dir / "diagnostics"
        diag_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        diag_path = diag_dir / f"{name}-{server['provider_id']}-{stamp}.log"
        header = f"devbox up {name}: {headline}\nreason: {reason}\nserver: {server['provider_id']} {server['ip']}\n\n"
        diag_path.write_text(startup.redact(header + text, secret_values))
        details["diagnostics"] = str(diag_path)
    except (DevboxError, OSError) as e:
        details["diagnostics_error"] = str(e)

    cleanup = None
    if ctx.args.cleanup_on_failure:
        if state["created"] and state["snapshot"] is None:
            cleanup = {"requested": True, "deleted": False}
            try:
                provider = ctx.provider_for(server)
                provider.delete_server(server["provider_id"])
                still_there = any(s["id"] == server["provider_id"] for s in provider.list_servers())
                if still_there:
                    cleanup["error"] = "Hetzner still lists the server after deleting it"
                else:
                    cleanup["deleted"] = True
                    ctx.event(server, "setup_cleanup")
                    db.mark_deleted(ctx.conn, server["id"])
                    ctx.known_hosts(server).unlink(missing_ok=True)
            except DevboxError as e:
                cleanup["error"] = str(e)
        else:
            cleanup = {"requested": True, "deleted": False,
                       "skipped": "only a fresh server created by this run is deleted; this one was reused or restored"}
    details["cleanup"] = cleanup

    deleted = bool(cleanup and cleanup.get("deleted"))
    details["server_retained"] = details["billable"] = not deleted
    if not deleted:
        db.update_server(ctx.conn, server["id"], setup_stage=stage, setup_error=reason[:500],
                         diagnostics=str(diag_path) if diag_path else None)
        ctx.event(server, "setup_failed")

    rate = f" (~€{server['price_hourly']:.4f}/h)" if server["price_hourly"] is not None else ""
    lines.append(f"Server: {server['provider_id']} ({server['ip']})")
    if deleted:
        lines.append("State: deleted (--cleanup-on-failure); Hetzner no longer lists it")
    else:
        lines.append(f"State: setup failed at {stage}")
        lines.append(f"Server retained: still billable{rate}")
        if cleanup and cleanup.get("error"):
            lines.append(f"Cleanup failed: {cleanup['error']}")
        elif cleanup and cleanup.get("skipped"):
            lines.append(f"Cleanup skipped: {cleanup['skipped']}")
        if details["remote_may_still_run"]:
            lines.append("Remote setup may still be running.")
    if diag_path:
        lines.append(f"Diagnostics: {diag_path}")
    else:
        lines.append(f"Diagnostics: not collected ({details.get('diagnostics_error', 'unknown error')})")
    if not deleted:
        lines += ["", f"Retry startup: devbox up {name}", f"Delete server: devbox down {name}"]
    return DevboxError("\n".join(lines), code=code, exit_code=exit_code, details=details)


def server_summary(ctx: Context, server, snapshot=None, pruned=None) -> dict:
    """Usage, cost and activity for one server over its whole lifetime."""
    usage = costs.server_usage(server)
    project_total = costs.summarize(ctx.cost_items(server["project"]))
    snap = None
    if snapshot is not None:
        item = costs.snapshot_item(snapshot)
        snap = {**db.row_dict(snapshot), "monthly_cost": item["price_monthly"]}
    return {
        "server": row(server),
        "uptime_seconds": usage["seconds"],
        "billed_hours": usage["billed_hours"],
        "cost": usage["cost"],
        "ipv4_cost": usage["ipv4_cost"],
        "currency": costs.CURRENCY,
        "activity": db.event_counts(ctx.conn, server["id"]),
        "snapshot": snap,
        "deleted_snapshots": pruned or [],
        "project_total": project_total["total"],
        "project_servers": project_total["servers"],
    }


ACTIVITY_LABELS = [
    ("sync", "sync"), ("exec", "exec"), ("exec_detach", "background start"),
    ("expose", "expose"), ("up", "up"), ("touch", "touch"), ("pull", "pull"),
    ("forward", "port forward"), ("db_dump", "database dump"), ("db_restore", "database restore"),
    ("ps", "ps"), ("logs", "logs"), ("stop", "stop"), ("ssh", "ssh"), ("reuse", "reuse of a paid hour"),
]


def summary_lines(summary: dict) -> list[str]:
    s = summary["server"]
    rate = f"€{s['price_hourly']:.4f}/h" if s["price_hourly"] is not None else "unknown price"
    lines = [
        f"  {s['server_type']} in {s['location']}, up {costs.duration(summary['uptime_seconds'])} "
        f"({summary['billed_hours']} billed hours at {rate})",
        f"  cost: {costs.money(summary['cost'])} (estimate, "
        + (f"server + {costs.money(summary['ipv4_cost'])} IPv4" if summary.get("ipv4_cost") else "server only")
        + ", incl. VAT)",
    ]
    counts = summary["activity"]
    parts = [f"{counts[k]} {label}{'s' if counts[k] != 1 else ''}" for k, label in ACTIVITY_LABELS if counts.get(k)]
    if parts:
        lines.append(f"  activity: {', '.join(parts)}")
    snap = summary["snapshot"]
    if snap:
        size = f"{snap['size_gb']:.1f} GB" if snap["size_gb"] is not None else "size unknown"
        lines.append(
            f"  snapshot {snap['image_id']}: {size}, ~{costs.money(snap['monthly_cost'])}/month "
            f"while kept; `devbox up {s['project']}` restores it"
        )
    for image_id in summary["deleted_snapshots"]:
        lines.append(f"  deleted older snapshot {image_id}")
    lines.append(
        f"  project total: {costs.money(summary['project_total'])} over {summary['project_servers']} "
        f"server{'s' if summary['project_servers'] != 1 else ''} (incl. snapshots)"
    )
    return lines


def prune_snapshots(ctx: Context, project: str) -> list[int]:
    """Delete snapshots beyond `keep_snapshots`, oldest first. Returns deleted image ids."""
    deleted = []
    for snap in db.snapshots(ctx.conn, project)[ctx.cfg.keep_snapshots:]:
        try:
            ctx.provider_for(snap).delete_image(snap["image_id"])
        except DevboxError as e:
            print(f"warning: could not delete old snapshot {snap['image_id']}: {e}", file=sys.stderr)
            continue
        db.mark_snapshot_deleted(ctx.conn, snap["id"])
        deleted.append(snap["image_id"])
    return deleted


def snapshot_expiry(ctx: Context, snap) -> tuple[datetime | None, str | None]:
    """When `snapshot_max_age` lets idle-check delete this snapshot, and why it is kept anyway (or None)."""
    max_age = config.parse_duration(ctx.cfg.snapshot_max_age)
    if max_age is None:
        return None, None
    expires = costs.parse_ts(snap["created_at"]) + max_age
    server = db.active_server(ctx.conn, snap["project"])
    if server is not None and server["provider"] == snap["provider"]:
        return expires, "the project has a server"
    if db.list_databases(ctx.conn, snap["project"]):
        source = db.get_server(ctx.conn, snap["server_id"]) if snap["server_id"] else None
        if source is None or undumped_databases(ctx, source):
            return expires, "it holds database data that has no dump"
    return expires, None


def expiry_label(ctx: Context, snap) -> str | None:
    expires, kept = snapshot_expiry(ctx, snap)
    if expires is None:
        return None
    if kept:
        return f"older than {ctx.cfg.snapshot_max_age}, but kept: {kept}" if expires <= datetime.now(timezone.utc) else None
    return f"deleted automatically after {expires.date().isoformat()}"


def expire_snapshots(ctx: Context, now: datetime) -> list[dict]:
    """Delete snapshots older than `snapshot_max_age` (idle-check). Caller holds the lock."""
    results = []
    for snap in db.snapshots(ctx.conn):
        expires, kept = snapshot_expiry(ctx, snap)
        if expires is None or expires > now or kept:
            continue
        entry = {"project": snap["project"], "snapshot": snap["image_id"], "created_at": snap["created_at"],
                 "action": "delete_snapshot"}
        if ctx.args.dry_run:
            entry["dry_run"] = True
        else:
            try:
                ctx.provider_for(snap).delete_image(snap["image_id"])
                db.mark_snapshot_deleted(ctx.conn, snap["id"])
            except DevboxError as e:
                entry["error"] = str(e)
        results.append(entry)
    return results


def snapshot_server(ctx: Context, server):
    """Shut the server down and snapshot it. On failure, try to power it back on."""
    name = server["project"]
    provider = ctx.provider_for(server)
    providers.require(provider, "has_snapshots", "snapshots, so it cannot pause")
    if server["power"] not in POWERED_DOWN:
        print(f"cleaning up {name} before the snapshot...", file=sys.stderr)
        try:
            ctx.remote(server).prepare_snapshot()
        except DevboxError as e:
            print(f"warning: cleanup before the snapshot failed, snapshotting as is: {e}", file=sys.stderr)
    print(f"shutting down {name} for a snapshot...", file=sys.stderr)
    provider.shutdown(server["provider_id"])
    db.update_server(ctx.conn, server["id"], power="off")
    print("creating snapshot (this can take a few minutes)...", file=sys.stderr)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    try:
        info = provider.create_snapshot(server["provider_id"], name, f"devbox {name} {stamp}")
    except DevboxError as e:
        try:
            provider.poweron(server["provider_id"])
            db.update_server(ctx.conn, server["id"], power="running")
            kept = "the server was kept and powered on again"
        except DevboxError:
            kept = (
                f"the server was kept but is powered off (still billed); "
                f"`devbox up {name}` powers it on"
            )
        raise DevboxError(f"snapshot failed, {kept}: {e}")
    snap_id = db.insert_snapshot(
        ctx.conn, name, info["id"], server_id=server["id"],
        server_type=server["server_type"], location=server["location"],
        architecture=info["architecture"], size_gb=info["size_gb"], disk_gb=info["disk_gb"],
        price_per_gb_month=ctx.snapshot_price(), created_at=info.get("created"),
        provider=provider.name,
    )
    return db.get_snapshot(ctx.conn, snap_id)


def take_down(ctx: Context, server, snapshot: bool, event: str) -> dict:
    """Delete a project's server, optionally snapshotting it first. Caller holds the lock."""
    name = server["project"]
    provider = ctx.provider_for(server)
    providers.require(provider, "can_delete", "deleting servers")
    snap = None
    pruned: list[int] = []
    started = time.monotonic()
    if snapshot:
        latest = db.latest_snapshot(ctx.conn, name)
        if server["power"] in POWERED_DOWN and latest and latest["server_id"] == server["id"]:
            # An earlier pause saved this snapshot but failed to delete the
            # (already shut down) server; finish that instead of a second snapshot.
            print(f"reusing snapshot {latest['image_id']} from the earlier pause...", file=sys.stderr)
            snap = latest
        else:
            snap = snapshot_server(ctx, server)

    try:
        provider.delete_server(server["provider_id"])
    except DevboxError as e:
        if snap is None:
            raise
        raise DevboxError(
            f"snapshot {snap['image_id']} is saved, but deleting server {server['provider_id']} failed: {e}. "
            f"The server is shut down and still billed. Run `devbox pause {name}` again to finish "
            f"(it reuses this snapshot), or `devbox up {name}` to power the server back on."
        )
    billing.record_action_time(ctx.cfg.state_dir, "pause" if snapshot else "down", time.monotonic() - started)
    ctx.event(server, event)
    db.mark_deleted(ctx.conn, server["id"])
    ctx.known_hosts(server).unlink(missing_ok=True)
    if snapshot:
        pruned = prune_snapshots(ctx, name)
    else:
        ctx.manifest(name).unlink(missing_ok=True)
    return server_summary(ctx, db.get_server(ctx.conn, server["id"]), snap, pruned)


def cmd_down(ctx: Context) -> int:
    with ctx.project_lock(ctx.args.name):  # an `up` of the same project finishes first
        return down_locked(ctx)


def down_locked(ctx: Context) -> int:
    name = ctx.args.name
    snapshot = ctx.args.snapshot
    if ctx.args.at_hour_end:
        if getattr(ctx.args, "dump", False):
            raise DevboxError("--dump can't be combined with --at-hour-end; dump now with `devbox db dump`")
        if not snapshot:
            with ctx.lock():
                server = db.active_server(ctx.conn, db.require_project(ctx.conn, name)["name"])
                if server is not None:
                    refuse_if_hosting_workspaces(ctx, server)
                    refuse_unsaved_databases(ctx, server)
        return request_stop_at_hour_end(ctx, name, "pause" if snapshot else "down")
    with ctx.lock():
        db.require_project(ctx.conn, name)
        ctx.reconcile()
        server = db.active_server(ctx.conn, name)
        if server is None:
            emit(ctx.args, {"project": name, "deleted": None}, f"{name} has no server")
            return 0
        dumps = []
        refuse_if_hosting_workspaces(ctx, server)
        if not snapshot and not getattr(ctx.args, "dump", False):
            refuse_unsaved_databases(ctx, server)
        workspace = ctx.is_workspace(server)
        if getattr(ctx.args, "dump", False):
            if server["status"] != "running" or (workspace and server["power"] in POWERED_DOWN):
                raise DevboxError(f"{'workspace' if workspace else 'server'} for {name} is not running; "
                                  f"cannot dump databases" + (f" (`devbox up {name}` starts it)" if workspace else ""))
            dumps = dump_all_databases(ctx, server, name)
        if workspace:
            summary = take_down_workspace(ctx, server, snapshot, "pause" if snapshot else "down")
            summary["dumps"] = dumps
            lines = workspace_down_lines(ctx, server, snapshot, dumps)
            summary["next"] = workspace_down_guidance(name, snapshot)
            emit(ctx.args, {"project": name, "deleted": None if snapshot else server["provider_id"], **summary},
                 "\n".join(lines + guidance_lines(summary["next"])))
            return 0
        summary = take_down(ctx, server, snapshot, "pause" if snapshot else "down")
        remaining = db.latest_snapshot(ctx.conn, name)
    summary["dumps"] = dumps
    lines = [f"{'paused' if snapshot else 'deleted'} server {server['provider_id']} for {name}", *summary_lines(summary)]
    lines += [f"  dumped {d['database']} ({human_size(d['bytes'])}) to {d['path']}" for d in dumps]
    if not snapshot and remaining:
        lines.append(
            f"  note: snapshot {remaining['image_id']} from {remaining['created_at'][:10]} is kept; "
            f"the next `devbox up {name}` restores it (use --fresh for a clean server)"
        )
    guidance = down_guidance(ctx, name, snapshot, remaining)
    lines += guidance_lines(guidance)
    emit(ctx.args, {"project": name, "deleted": server["provider_id"], **summary, "next": guidance}, "\n".join(lines))
    return 0


def refuse_if_hosting_workspaces(ctx: Context, server) -> None:
    """A Hetzner server that is also registered as an own host carries workspaces: deleting or snapshotting the
    machine would destroy (or freeze) them behind the registry's back."""
    if ctx.is_workspace(server) or not server["ip"]:
        return
    for row in db.list_hosts(ctx.conn):
        target = row["ssh"].rpartition("@")[2].strip("[]")
        workspaces = [w["project"] for w in db.servers_on_host(ctx.conn, row["name"])]
        if target == server["ip"] and workspaces:
            raise DevboxError(
                f"{server['project']}'s server {server['ip']} is also the registered host '{row['name']}', which still "
                f"has workspaces ({', '.join(workspaces)}); deleting or pausing the machine would destroy them. "
                f"`devbox down PROJECT` each workspace, or `devbox host remove {row['name']} --force` first")


def dump_all_databases(ctx: Context, server, name: str) -> list[dict]:
    """Dump every registered database of a running workspace or server (`down --dump`, `host remove --dump`)."""
    dbs = db.list_databases(ctx.conn, name)
    if not dbs:
        raise DevboxError(f"{name} has no databases to dump; see `devbox db add`")
    dumps = []
    for database in dbs:
        print(f"dumping {name}: {database['name']}...", file=sys.stderr)
        dumps.append(dump_database(ctx, server, name, database))
    return dumps


def unsaved_databases(ctx: Context, server) -> list[str]:
    """Registered databases of a running server or workspace with no dump since it was last used."""
    return undumped_databases(ctx, server) if server["status"] == "running" else []


def undumped_databases(ctx: Context, server) -> list[str]:
    """Like `unsaved_databases`, also for a deleted server whose data lives on in a snapshot."""
    name = server["project"]
    used = db.last_use(ctx.conn, server).timestamp()
    return [d["name"] for d in db.list_databases(ctx.conn, name)
            if not any(Path(x["path"]).stat().st_mtime >= used for x in list_dumps(ctx, name, d["name"]))]


def refuse_unsaved_databases(ctx: Context, server) -> None:
    """`down` deletes database data: refuse while a registered database has no dump since the last use."""
    if getattr(ctx.args, "no_dump", False):
        return
    name = server["project"]
    stale = unsaved_databases(ctx, server)
    if stale:
        dump = (f"dump now with `devbox db dump {name}`" if getattr(ctx.args, "at_hour_end", False)
                else f"`devbox down {name} --dump` dumps first")
        raise DevboxError(
            f"{name}'s database{'s' if len(stale) > 1 else ''} {', '.join(stale)} "
            f"{'have' if len(stale) > 1 else 'has'} no dump since the server was last used, and down deletes "
            f"the data: {dump}, `devbox pause {name}` keeps everything, or --no-dump deletes it anyway"
        )


def down_guidance(ctx: Context, name: str, paused: bool, snapshot) -> dict:
    """What to do after `pause`/`down` (`next` in --json): save what was learned, tell the user how to go on."""
    if snapshot:
        took = db.typical_startup(ctx.conn, name, "restore")
        how = "restores this snapshot" if paused else \
            f"restores the older snapshot from {snapshot['created_at'][:10]} (--fresh for a clean server)"
    else:
        took = db.typical_startup(ctx.conn, name, "create")
        how = "starts a clean server"
    about = f", about {startup.duration_label(took)}" if took is not None else ""
    return {
        "steps": [f"if you learned anything about running {name}, update the notes: "
                  f"`devbox project notes {name} --set-file -`"],
        "tell_user": f"{name} is {'paused' if paused else 'deleted'}; `devbox up {name}` {how}{about}",
        "startup_seconds": took,
    }


def request_stop_at_hour_end(ctx: Context, name: str, action: str) -> int:
    with ctx.lock():
        db.require_project(ctx.conn, name)
        ctx.reconcile()
        server = db.active_server(ctx.conn, name)
        if server is None:
            emit(ctx.args, {"project": name, "stop_action": None}, f"{name} has no server")
            return 0
        providers.require(ctx.provider_for(server), "has_billing", "--at-hour-end (it has no billing hours)")
        db.request_stop(ctx.conn, server["id"], action)
        server = db.get_server(ctx.conn, server["id"])
    info = idle_info(ctx, server, datetime.now(timezone.utc))
    enforcement = autostop.enforcement(ctx.cfg)
    warning = None
    if enforcement["status"] != admin.OK:
        warning = (f"nothing will carry this out: idle shutdown is not enforced ({enforcement['detail']}; "
                   f"fix: {enforcement['fix']}). The server keeps running and costing money")
    data = {"project": name, "server": server["provider_id"], "stop_action": action,
            "paid_until": info["paid_until"], "planned_at": info["planned_at"], "warning": warning}
    lines = [
        f"{name}: will {action} server {server['provider_id']} at about {clock(info['planned_at'])}, before the "
        f"next billing hour starts at {clock(info['paid_until'])}; until then the server stays usable",
        f"  using it (`up`, `exec`, `sync`, `touch`, ...) cancels this; a running foreground exec or "
        f"--keep-alive job postpones it to the next hour",
    ]
    if warning:
        lines.append(f"warning: {warning}")
    emit(ctx.args, data, "\n".join(lines))
    return 0


def project_idle_timeout(ctx: Context, project) -> tuple[str, timedelta | str | None]:
    value = project["idle_timeout"] or ctx.cfg.idle_timeout
    return value, config.parse_idle_timeout(value)


def idle_scheduler_warning(ctx: Context) -> tuple[dict, str | None]:
    """Idle-check enforcement, and a warning when timeouts are set but nothing (healthy) enforces them."""
    sched = autostop.enforcement(ctx.cfg)
    if sched["status"] == admin.OK:
        return sched, None
    return sched, f"idle shutdown is not enforced: {sched['detail']} (fix: {sched['fix']})"


def idle_info(ctx: Context, server, now: datetime) -> dict:
    """When (and how) the server will be stopped, as far as idle-check is concerned.

    `policy` is "timeout" (idle for a fixed time), "hour-end" (idle, then just
    before the next billing hour), "requested" (`pause/down --at-hour-end`) or
    "off". `remaining_seconds` is the time until the stop is due (<= 0: due
    now), or None when nothing will stop the server. A hold (`touch --for`)
    moves the earliest stop to its end; after that the normal rules apply,
    counted from the last real activity.
    """
    project = db.get_project(ctx.conn, server["project"])
    setting, timeout = project_idle_timeout(ctx, project)
    last = db.last_activity(ctx.conn, server)
    idle = now - last
    created = costs.parse_ts(server["created_at"])
    hold = costs.parse_ts(server["hold_until"]) if server["hold_until"] else None
    if hold is not None and hold <= now:
        hold = None
    info = {
        "last_activity": last.isoformat(timespec="seconds"),
        "idle_seconds": int(idle.total_seconds()),
        "idle_timeout": setting,
        "policy": "off",
        "planned_action": ctx.cfg.idle_action,
        "paid_until": billing.next_boundary(created, now).isoformat(timespec="seconds"),
        "planned_at": None,
        "remaining_seconds": None,
        "missed_boundary": None,
        "hold_until": hold.isoformat(timespec="seconds") if hold else None,
    }
    if not ctx.provider_for(server).capabilities.can_delete:
        return info  # own hardware: devbox never stops or deletes workspaces by itself
    if server["stop_action"]:
        info.update(policy="requested", planned_action=server["stop_action"])
        ready = costs.parse_ts(server["stop_requested_at"])
    elif timeout == config.HOUR_END and not ctx.bills(server):
        return info  # billing hours do not exist here
    elif timeout == config.HOUR_END:
        info["policy"] = "hour-end"
        ready = last + config.parse_duration(ctx.cfg.min_idle)
    elif timeout is None:
        return info
    else:
        due = max(last + timeout, hold) if hold else last + timeout
        info.update(policy="timeout", planned_at=due.isoformat(timespec="seconds"),
                    remaining_seconds=int((due - now).total_seconds()))
        return info
    if hold:
        ready = max(ready, hold)
    action_time = billing.action_time(ctx.cfg.state_dir, info["planned_action"])
    margin = config.parse_duration(ctx.cfg.billing_margin)
    interval = timedelta(minutes=ctx.check_interval())
    planned = billing.planned_stop(created, ready, now, interval, action_time, margin)
    missed = billing.missed_boundary(created, ready, now, action_time, margin)
    info.update(
        planned_at=planned.isoformat(timespec="seconds"),
        remaining_seconds=int((planned - now).total_seconds()),
        missed_boundary=missed.isoformat(timespec="seconds") if missed else None,
    )
    return info


def idle_limit(e: dict) -> str:
    if e["policy"] == "requested":
        return f"{e['planned_action']} requested at hour end"
    if e["policy"] == "hour-end":
        return f"hour-end, paid until {clock(e['paid_until'])}"
    return e["idle_timeout"]


def cmd_idle_check(ctx: Context) -> int:
    ctx.cfg.state_dir.mkdir(parents=True, exist_ok=True)
    with open(ctx.cfg.state_dir / "idle-check.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            emit(ctx.args, [], "another idle-check is still running; skipped")
            return 0
        try:
            results = idle_check(ctx)
        except DevboxError as e:
            if not ctx.args.dry_run:
                autostop.record_run(ctx.cfg.state_dir, str(e))
            raise
        errors = [f"{e['project']}: {e['action']} failed: {e['error']}" for e in results if "error" in e]
        if not ctx.args.dry_run:
            autostop.record_run(ctx.cfg.state_dir, "; ".join(errors) or None)
    print_idle_check(ctx, results)
    return 1 if errors else 0


def idle_check(ctx: Context) -> list[dict]:
    now = datetime.now(timezone.utc)
    results = []
    with ctx.lock():
        ctx.reconcile()
        for server in db.active_servers(ctx.conn):
            info = idle_info(ctx, server, now)
            action = info["planned_action"]
            entry = {"project": server["project"], "server": server["provider_id"], **info, "action": None}
            remaining = info["remaining_seconds"]
            if remaining is None or remaining > 0:
                results.append(entry)
                continue
            problem = unsupported_idle_action(ctx, server, action)
            if problem:
                entry["skipped"] = problem
                results.append(entry)
                continue
            # Never interrupt work in progress: foreground `exec` commands and
            # keep-alive background jobs. If that can't be checked, do nothing.
            if server["power"] != "off":
                try:
                    busy = ctx.remote(server).running_work()
                except DevboxError as e:
                    entry["skipped"] = f"could not check for running work: {e}"
                    results.append(entry)
                    continue
                if busy:
                    entry["busy"] = busy
                    results.append(entry)
                    continue
            # Recheck activity right before acting; a command may have just started.
            latest = idle_info(ctx, db.get_server(ctx.conn, server["id"]), datetime.now(timezone.utc))
            if latest["remaining_seconds"] is None or latest["remaining_seconds"] > 0 or latest["planned_action"] != action:
                entry.update({**latest, "action": None})
                results.append(entry)
                continue
            entry["action"] = action
            if ctx.args.dry_run:
                entry["dry_run"] = True
            else:
                try:
                    event = f"hour_end_{action}" if info["policy"] == "requested" else f"idle_{action}"
                    entry["summary"] = take_down(ctx, server, action == "pause", event)
                except DevboxError as e:
                    entry["error"] = str(e)
            results.append(entry)
        results += expire_snapshots(ctx, now)
    return results


def unsupported_idle_action(ctx: Context, server, action: str) -> str | None:
    """Why the provider cannot carry out `pause` or `down`, or None."""
    caps = ctx.provider_for(server).capabilities
    if not caps.can_delete:
        return f"its provider cannot delete servers, so it cannot {action}"
    if action == "pause" and not caps.has_snapshots:
        return "its provider has no snapshots, so it cannot pause"
    try:
        refuse_if_hosting_workspaces(ctx, server)
    except DevboxError as e:
        return str(e)
    return None


def print_idle_check(ctx: Context, results: list[dict]) -> None:
    lines = []
    for e in results:
        if "snapshot" in e:
            what = f"{e['project']}: snapshot {e['snapshot']} from {e['created_at'][:10]} is older than {ctx.cfg.snapshot_max_age}"
            lines.append(f"{what}, delete FAILED: {e['error']}" if "error" in e
                         else f"{what}, {'would delete it' if e.get('dry_run') else 'deleted'}")
            continue
        idle = costs.duration(e["idle_seconds"])
        limit = idle_limit(e)
        hourly = e["policy"] in ("hour-end", "requested")
        if e.get("busy"):
            kinds = ", ".join(sorted({b["kind"] for b in e["busy"]}))
            later = "; tried again before the next billing hour" if hourly else ""
            lines.append(f"{e['project']}: idle {idle} ({limit}), but {len(e['busy'])} "
                         f"{kinds}(s) still running; left alone{later}")
        elif e.get("skipped"):
            lines.append(f"{e['project']}: idle {idle} ({limit}), {e['skipped']}; left alone")
        elif e["action"] is None:
            if e["remaining_seconds"] is None:
                lines.append(f"{e['project']}: idle {idle}, idle shutdown off")
            elif e["hold_until"]:
                lines.append(f"{e['project']}: idle {idle} ({limit}), held until {clock(e['hold_until'])}; "
                             f"{e['planned_action']} at {clock(e['planned_at'])} at the earliest")
            elif hourly:
                lines.append(f"{e['project']}: idle {idle} ({limit}), "
                             f"{e['planned_action']} at about {clock(e['planned_at'])}")
            else:
                lines.append(f"{e['project']}: idle {idle}, "
                             f"{costs.duration(e['remaining_seconds'])} left of {e['idle_timeout']}")
        elif e.get("dry_run"):
            lines.append(f"{e['project']}: idle {idle} ({limit}), would {e['action']}")
        elif "error" in e:
            lines.append(f"{e['project']}: idle {idle}, {e['action']} FAILED: {e['error']}")
        else:
            verb = "paused" if e["action"] == "pause" else "deleted"
            lines.append(f"{e['project']}: idle {idle} ({limit}), {verb}")
            lines += summary_lines(e["summary"])
    emit(ctx.args, results, "\n".join(lines) or "no devbox servers")


def cmd_autostop_enable(ctx: Context) -> int:
    plan = autostop.enable(ctx.cfg, ctx.args.yes)
    lines = []
    if plan["installed"]:
        verb = "already enabled; verified" if plan["already_enabled"] else "enabled"
        lines.append(f"idle shutdown {verb} for {plan['config_dir']} (controller {plan['controller']}): "
                     f"idle-check every {autostop.INTERVAL_MINUTES} min, test run passed")
    elif plan["already_enabled"]:
        lines.append(f"already enabled for {plan['config_dir']}; `devbox autostop enable --yes` re-verifies it")
    else:
        lines.append(f"would {'replace' if plan['replaces'] else 'add'} this cron entry "
                     f"(controller {plan['controller']}, every {autostop.INTERVAL_MINUTES} min):")
    lines += [f"  {plan['marker']}", f"  {plan['entry']}"]
    if plan["replaces"] and not plan["installed"]:
        lines.append(f"replacing: {plan['replaces']}")
    lines.append(f"servers idle longer than their timeout ({plan['idle_timeout']} by default) are "
                 f"{'paused (snapshot kept)' if plan['idle_action'] == 'pause' else 'DELETED'}; output goes to {plan['log']}")
    lines += [f"warning: {w}" for w in plan["warnings"]]
    if not plan["installed"] and not plan["already_enabled"]:
        lines.append("nothing changed; run `devbox autostop enable --yes` to test-run the command and install it")
    emit(ctx.args, plan, "\n".join(lines))
    return 0


def cmd_autostop_disable(ctx: Context) -> int:
    result = autostop.disable(ctx.cfg, ctx.args.yes)
    if result["entry"] is None:
        text = f"autostop is not enabled for {result['config_dir']}"
    elif result["removed"]:
        text = f"removed the autostop cron entry for {result['config_dir']}; idle servers are no longer paused automatically"
    else:
        text = f"would remove:\n  {result['entry']}\nnothing changed; run `devbox autostop disable --yes`"
    if result["manual_schedule"]:
        text += "\nnote: another idle-check schedule (not managed by autostop) is still installed"
    emit(ctx.args, result, text)
    return 0


def cmd_autostop_status(ctx: Context) -> int:
    now = datetime.now(timezone.utc)
    crontab = autostop.read_crontab()
    config_dir, state_dir = autostop.homes()
    hetzner_error = None
    try:
        ctx.reconcile()
    except DevboxError as e:
        hetzner_error = str(e)
    enforcement = autostop.enforcement(ctx.cfg, now)
    creds = autostop.credentials(ctx.cfg)
    covered = autostop.coverage(crontab)
    mine = next((c for c in covered if c["this_config"]), None)
    runs = autostop.read_json(Path(state_dir) / autostop.RUNS_FILE)

    own_entry = autostop.this_entry(crontab)
    interval = autostop.entry_interval(own_entry["line"]) if own_entry else autostop.MANUAL_INTERVAL_MINUTES
    servers = []
    for server in db.active_servers(ctx.conn):
        info = idle_info(ctx, server, now)
        entry = {"project": server["project"], "server": server["provider_id"], **info,
                 "eligible_at": None, "first_check": None}
        if info["remaining_seconds"] is not None:
            eligible = now + timedelta(seconds=info["remaining_seconds"])
            entry["eligible_at"] = eligible.isoformat(timespec="seconds")
            if enforcement["status"] == admin.OK:
                entry["first_check"] = autostop.next_check(max(now, eligible), interval).isoformat(timespec="seconds")
        servers.append(entry)
    hourly = any(s["policy"] in ("hour-end", "requested") for s in servers) or \
        config.parse_idle_timeout(ctx.cfg.idle_timeout) == config.HOUR_END

    covered_ids = {c["controller"] for c in covered if c["controller"]}
    uncovered: dict[str, list[str]] = {}
    for s in ctx.foreign_servers:
        if s["controller"] not in covered_ids:
            uncovered.setdefault(s["controller"], []).append(s["name"])
    uncovered_list = [{"controller": c, "servers": names} for c, names in sorted(uncovered.items())]

    data = {
        "healthy": enforcement["status"] == admin.OK and creds["status"] != admin.FAIL,
        "enforcement": enforcement, "credentials": creds,
        "config_dir": config_dir, "state_dir": state_dir, "controller": ctx.provider.controller_id,
        "entry": mine, "interval_minutes": interval if mine else None,
        "idle_timeout": ctx.cfg.idle_timeout, "idle_action": ctx.cfg.idle_action,
        "runs": runs, "servers": servers, "coverage": covered,
        "uncovered_controllers": uncovered_list, "hetzner_error": hetzner_error,
    }

    local = local_time
    lines = [f"[{STATUS_MARK[enforcement['status']]}] idle shutdown: {enforcement['detail']}"]
    if enforcement["status"] != admin.OK and enforcement["fix"]:
        lines.append(f"       fix: {enforcement['fix']}")
    lines.append(f"[{STATUS_MARK[creds['status']]}] credentials: {creds['detail']}")
    lines.append(f"config {config_dir}, state {state_dir}, controller {ctx.provider.controller_id}")
    lines.append(f"default timeout {ctx.cfg.idle_timeout}, then {ctx.cfg.idle_action}; per-project timeouts apply")
    if runs:
        parts = [f"last {k.removeprefix('last_')} {local(runs[k])}"
                 for k in ("last_run", "last_success", "last_failure") if runs.get(k)]
        lines.append("runs: " + ", ".join(parts))
    for s in servers:
        if s["eligible_at"] is None:
            lines.append(f"{s['project']}: idle {costs.duration(s['idle_seconds'])}, idle shutdown off")
            continue
        when = f"first check {local(s['first_check'])}" if s["first_check"] else "but nothing will act on it"
        if s["hold_until"]:
            when = f"held until {local(s['hold_until'])}, {when}"
        if s["policy"] == "timeout":
            lines.append(f"{s['project']}: idle {costs.duration(s['idle_seconds'])} of {s['idle_timeout']}, "
                         f"eligible {local(s['eligible_at'])}, {when}")
        else:
            lines.append(f"{s['project']}: idle {costs.duration(s['idle_seconds'])} ({idle_limit(s)}), "
                         f"{s['planned_action']} from {local(s['eligible_at'])}, {when}")
        if s["missed_boundary"]:
            lines.append(f"  the billing hour that ended {clock(s['missed_boundary'])} was not used to stop it "
                         f"(work was running, or no check ran in time); the next hour is already paid")
    if servers:
        lines.append("  a running foreground exec or --keep-alive job postpones the action until it ends")
    if mine and hourly and interval > autostop.INTERVAL_MINUTES:
        lines.append(f"note: idle-check runs every {interval} min, so hour-end stops start up to {interval} min "
                     f"earlier than needed; `devbox autostop enable --yes` updates it to every "
                     f"{autostop.INTERVAL_MINUTES} min")
    if covered:
        lines.append("cron entries on this machine:")
        for c in covered:
            this = " (this config)" if c["this_config"] else ""
            lines.append(f"  {c['config_dir']}: controller {c['controller'] or 'unknown'}{this}")
    for u in uncovered_list:
        lines.append(f"warning: controller {u['controller'] or '?'} has server(s) in this Hetzner project that no "
                     f"autostop entry on this machine covers: {', '.join(u['servers'])}")
    if hetzner_error:
        lines.append(f"note: Hetzner not checked ({hetzner_error}); servers and other controllers may be out of date")
    emit(ctx.args, data, "\n".join(lines))
    return 0 if data["healthy"] else 1


MAX_HOLD = timedelta(hours=24)


def parse_hold(value: str) -> timedelta:
    hold = config.parse_duration(value)
    if hold is None or hold <= timedelta(0) or hold > MAX_HOLD:
        raise DevboxError(f"invalid hold '{value}': use a duration up to 24h, like 30m or 2h")
    return hold


def cmd_touch(ctx: Context) -> int:
    if ctx.args.hold and ctx.args.clear:
        raise DevboxError("use either --for or --clear")
    hold = parse_hold(ctx.args.hold) if ctx.args.hold else None
    server = ctx.running_server(ctx.args.name)
    now = datetime.now(timezone.utc)
    if hold:
        db.update_server(ctx.conn, server["id"], hold_until=(now + hold).isoformat(timespec="seconds"))
    elif ctx.args.clear:
        db.update_server(ctx.conn, server["id"], hold_until=None)
    ctx.event(server, "touch")
    info = idle_info(ctx, db.get_server(ctx.conn, server["id"]), now)
    left = info["remaining_seconds"]
    if left is None:
        when = "idle shutdown is off"
    elif info["policy"] == "hour-end":
        verb = "paused" if info["planned_action"] == "pause" else "deleted"
        when = f"without more activity the server is {verb} at about {clock(info['planned_at'])}"
    else:
        when = f"idle shutdown in {costs.duration(left)} without activity"
    if info["hold_until"]:
        text = f"held until {clock(info['hold_until'])}: idle shutdown waits until then; " \
               f"`devbox touch {ctx.args.name} --clear` ends it early. After the hold: {when}"
    else:
        text = ("hold cleared; " if ctx.args.clear else "activity recorded; ") + when
    emit(ctx.args, {"project": ctx.args.name, **info}, text)
    return 0


def capacity_line(c: dict) -> str:
    """`load 0.42 on 2 cores, 2.1 of 3.7 GB memory free, 28.3 of 38.1 GB disk free`"""
    return (f"load {c['load']['5m']:.2f} on {c['cores']} core{'s' if c['cores'] != 1 else ''} (5 min avg), "
            f"{c['memory_free_gb']:.1f} of {c['memory_gb']:.1f} GB memory free, "
            f"{c['disk_free_gb']:.1f} of {c['disk_gb']:.1f} GB disk free")


def cmd_status(ctx: Context) -> int:
    orphans = ctx.reconcile()
    host_notes = []
    for host_row in db.list_hosts(ctx.conn):
        host_notes += ctx.reconcile_host(host_row["name"])
    if ctx.args.name:
        projects = [db.require_project(ctx.conn, ctx.args.name)]
    else:
        projects = db.list_projects(ctx.conn)

    now = datetime.now(timezone.utc)
    result = []
    for p in projects:
        server = db.active_server(ctx.conn, p["name"])
        snap = db.latest_snapshot(ctx.conn, p["name"])
        entry = {
            "project": p["name"],
            "server": row(server),
            "processes": None,
            "capacity": None,
            "snapshot": {**db.row_dict(snap), "monthly_cost": costs.snapshot_item(snap)["price_monthly"]} if snap else None,
        }
        if server:
            entry["uptime"] = uptime(server["created_at"])
            entry["usage"] = costs.server_usage(server)
            entry["idle"] = idle_info(ctx, server, now)
            entry["monthly_cap_hint"] = costs.monthly_cap_hint(db.all_servers(ctx.conn, p["name"]), now)
            entry["previews"] = [preview_dict(r) for r in db.previews(ctx.conn, server["id"])]
            if server["status"] == "running" and server["power"] not in POWERED_DOWN:
                try:
                    entry["processes"], entry["capacity"] = ctx.remote(server).overview()
                except DevboxError as e:
                    entry["processes_error"] = str(e)
        result.append(entry)

    month = month_spend(ctx, ctx.args.name, now)
    budget = budget_status(ctx)

    lines = []
    for e in result:
        s = e["server"]
        snap = e["snapshot"]
        if not s:
            if snap:
                size = f"{snap['size_gb']:.1f} GB" if snap["size_gb"] is not None else "size unknown"
                lines.append(
                    f"{e['project']}: paused, snapshot {snap['image_id']} from "
                    f"{snap['created_at'][:16].replace('T', ' ')} ({size}, ~{costs.money(snap['monthly_cost'])}/month)"
                )
                expiry = expiry_label(ctx, db.get_snapshot(ctx.conn, snap["id"]))
                if expiry:
                    lines.append(f"  {expiry}")
            elif ctx.args.name:
                lines.append(f"{e['project']}: no server")
            continue
        if ctx.is_workspace(s):
            state = "paused" if s["power"] in POWERED_DOWN else server_state(s)
            lines.append(f"{e['project']}: {state} workspace {s['provider_id']} on host {s['host']} "
                         f"({s['server_type']}) {s['ip'] or 'no address'} (up {e['uptime']})")
            if s["status"] == "creating" and s["setup_error"]:
                lines.append(f"  {s['setup_error'].splitlines()[0]}")
                lines.append(f"  `devbox up {e['project']}` retries setup, `devbox down {e['project']}` deletes it")
            elif state == "paused":
                lines.append(f"  stopped, files kept: `devbox up {e['project']}` starts it, "
                             f"`devbox down {e['project']}` deletes it")
            lines.append("  cost: none (own hardware)")
        else:
            lines.append(
                f"{e['project']}: {server_state(s)} {s['server_type']} {s['location']} {s['ip']} "
                f"(id {s['provider_id']}, up {e['uptime']})"
            )
        if ctx.is_workspace(s):
            pass
        elif s["power"] in POWERED_DOWN:
            lines.append(f"  powered off but still billed: `devbox up {e['project']}` starts it, "
                         f"`devbox pause {e['project']}` removes it")
        elif s["status"] == "creating" and s["setup_error"]:
            lines.append(f"  {s['setup_error'].splitlines()[0]}")
            if s["diagnostics"]:
                lines.append(f"  diagnostics: {s['diagnostics']}")
            lines.append(f"  still billed: `devbox up {e['project']}` retries setup, `devbox down {e['project']}` deletes it")
        if not ctx.is_workspace(s):
            lines.append(f"  cost: {cost_line(e['usage'], s)}")
        if e.get("capacity"):
            lines.append(f"  capacity: {capacity_line(e['capacity'])}")
        idle = e["idle"]
        idle_for = costs.duration(idle["idle_seconds"])
        if idle["hold_until"] and idle["policy"] != "off":
            lines.append(f"  held until {clock(idle['hold_until'])} (`devbox touch {e['project']} --clear` ends it)")
        if idle["policy"] == "off":
            lines.append(f"  idle {idle_for} (idle shutdown off)")
        elif idle["policy"] == "timeout":
            lines.append(
                f"  idle {idle_for}, {idle['planned_action']} after {idle['idle_timeout']} "
                f"({costs.duration(max(0, idle['remaining_seconds']))} left)"
            )
        else:
            why = (f"{idle['planned_action']} requested" if idle["policy"] == "requested"
                   else f"idle {idle_for}, hour-end")
            lines.append(
                f"  {why}: paid until {clock(idle['paid_until'])}, {idle['planned_action']} at about "
                f"{clock(idle['planned_at'])}"
            )
            if idle["policy"] == "requested":
                lines.append(f"  using the server (`up`, `exec`, `sync`, `touch`, ...) cancels the {idle['planned_action']}")
        if e.get("monthly_cap_hint"):
            h = e["monthly_cap_hint"]
            lines.append(
                f"  this month: {h['servers']} servers, {costs.hours(h['billed_hours'])} billed h, "
                f"{costs.money(h['spent'])}, on track for ~{costs.money(h['projected'])}; one server kept "
                f"running all month costs ~{costs.money(h['always_on'])} (`devbox project set {e['project']} "
                f"--idle-timeout off`)"
            )
        units = {u["name"]: u["active"] for u in e["processes"] or []}
        for pv in e.get("previews") or []:
            label = "preview" if pv["name"] == previews.DEFAULT else f"preview {pv['name']}"
            extra = []
            if pv["protected"]:
                extra.append(f"password in {ctx.cfg.state_dir / 'preview-auth' / (e['project'] + '.json')}")
            if e["processes"] is not None and units.get(pv["unit"]) != "active":
                extra.append(f"not running: `devbox expose {e['project']} {pv['port']}"
                             f"{'' if pv['name'] == previews.DEFAULT else ' --name ' + pv['name']}` restarts it")
            lines.append(f"  {label}: {pv['url']} -> port {pv['port']}" + (f" ({'; '.join(extra)})" if extra else ""))
        for proc in e["processes"] or []:
            lines.append(f"  {proc['name']}: {proc['active']} ({proc['sub']})")
        if "processes_error" in e:
            lines.append(f"  processes: {e['processes_error']}")
        if snap:
            lines.append(f"  snapshot {snap['image_id']} kept (~{costs.money(snap['monthly_cost'])}/month)")
    for o in orphans:
        lines.append(f"unregistered devbox server {o['name']} (id {o['id']}, {o['ip']})")
    for o in ctx.snapshot_orphans:
        lines.append(f"unregistered devbox snapshot {o['id']} ({o['description']})")
    controller = ctx.provider.controller_id
    foreign = ctx.foreign_servers
    if not lines:
        lines.append(f"no devbox servers for controller {controller}")
    if foreign:
        lines.append("other controllers' devbox servers in this Hetzner project (not managed from here):")
        for s in foreign:
            lines.append(f"  {s['name']} (id {s['id']}, {s['status']}, controller {s['controller']}, project {s['project'] or '?'})")
    elif not ctx.args.name and not ctx.hosts_only():
        lines.append("no devbox servers from other controllers in this Hetzner project")

    idle_enforcement = None
    if any(e["server"] and e["idle"]["remaining_seconds"] is not None for e in result):
        idle_enforcement, warning = idle_scheduler_warning(ctx)
        if warning:
            lines.append(f"warning: {warning}")
    lines += [f"note: {n}" for n in host_notes]
    scope = f" for {ctx.args.name}" if ctx.args.name else ""
    month_line = f"this month{scope}: {costs.money(month['total'])}"
    if budget and not ctx.args.name:
        month_line += f" of {costs.money(budget['budget'])} budget ({costs.money(budget['left'])} left)"
    if month["unknown_price"]:
        month_line += f", plus {month['unknown_price']} item(s) with unknown price"
    lines.append(month_line + " (see `devbox costs`)")
    emit(
        ctx.args,
        {"controller": controller, "scope": "controller", "projects": result, "unregistered": orphans,
         "unregistered_snapshots": ctx.snapshot_orphans, "other_controllers": foreign,
         "idle_enforcement": idle_enforcement, "month": month, "budget": budget},
        "\n".join(lines),
    )
    return 0


def cmd_costs(ctx: Context) -> int:
    a = ctx.args
    now = datetime.now(timezone.utc)
    since, until = costs.resolve_period(a.month, a.days, a.since, a.until, now)
    if a.project and not db.get_project(ctx.conn, a.project) and not db.all_servers(ctx.conn, a.project):
        raise DevboxError(f"unknown project '{a.project}'")

    summary = costs.summarize(ctx.cost_items(a.project), since, until, a.by, now)
    reuses = db.reuses(ctx.conn, a.project, since, until)
    summary["reuse"] = {"count": len(reuses), "saved": sum(r["price_hourly"] or 0 for r in reuses)}
    period = " to ".join(
        x for x in (
            since.date().isoformat() if since else "start",
            (until - timedelta(seconds=1)).date().isoformat() if until else "now",
        )
    )
    lines = [f"{'KEY':<24} {'SERVERS':>7} {'SNAPS':>5} {'TIME':>8} {'HOURS':>6} {'COST':>9}"]
    # Rows are rounded like the total below and apportioned so they add up to it.
    _, cents = costs.apportion([g["cost"] for g in summary["groups"]], summary["total"],
                               costs.money_digits(summary["total"]))
    for g, row_cents in zip(summary["groups"], cents):
        cost = costs.money(row_cents) + ("*" if g["unknown_price"] else "")
        lines.append(
            f"{g['key']:<24} {g['servers']:>7} {g['snapshots']:>5} {costs.duration(g['seconds']):>8} "
            f"{costs.hours(g['billed_hours']):>6} {cost:>9}"
        )
    lines.append(
        f"total {period}: {costs.money(summary['total'])} over {summary['servers']} "
        f"server{'s' if summary['servers'] != 1 else ''}, {costs.duration(summary['seconds'])} running"
        + (f", incl. {costs.money(summary['snapshot_total'])} for snapshots" if summary["snapshots"] else "")
        + (f", {costs.money(summary['ipv4_total'])} for IPv4" if summary["ipv4_total"] else "")
    )
    if summary["unknown_price"]:
        lines.append(f"* {summary['unknown_price']} item(s) without a known price are not counted")
    if reuses:
        n = len(reuses)
        lines.append(
            f"reused a paid hour {n} time{'s' if n != 1 else ''} instead of starting a new server "
            f"(hour-end, --at-hour-end): ~{costs.money(summary['reuse']['saved'])} saved, counting one billed "
            f"hour each; restore time not included"
        )
    lines.append(
        "Estimates incl. VAT: servers and their IPv4 per started hour and snapshots per GB, both capped per calendar month, "
        "with each month's cost spread over the time running in it. Traffic not included."
    )
    emit(ctx.args, summary, "\n".join(lines))
    return 0


def cmd_snapshot_list(ctx: Context) -> int:
    ctx.reconcile()
    snaps = db.snapshots(ctx.conn, ctx.args.name)
    data = []
    for s in snaps:
        item = costs.snapshot_item(s)
        data.append({**db.row_dict(s), "monthly_cost": item["price_monthly"], "cost_so_far": costs.server_usage(item)["cost"],
                     "expires": expiry_label(ctx, s)})
    lines = [f"{'IMAGE':<10} {'PROJECT':<16} {'CREATED':<16} {'SIZE':>7} {'FROM':<12} {'€/MONTH':>8} {'SO FAR':>8}"]
    for d in data:
        size = f"{d['size_gb']:.1f}G" if d["size_gb"] is not None else "?"
        lines.append(
            f"{d['image_id']:<10} {d['project']:<16} {d['created_at'][:16].replace('T', ' '):<16} "
            f"{size:>7} {(d['server_type'] or '?'):<12} {costs.money(d['monthly_cost']):>8} {costs.money(d['cost_so_far']):>8}"
            + (f"  {d['expires']}" if d["expires"] else "")
        )
    for o in ctx.snapshot_orphans:
        lines.append(f"unregistered devbox snapshot {o['id']} ({o['description']})")
    emit(ctx.args, {"snapshots": data, "unregistered": ctx.snapshot_orphans},
         "\n".join(lines) if data or ctx.snapshot_orphans else "no snapshots")
    return 0


def cmd_snapshot_delete(ctx: Context) -> int:
    image_id = ctx.args.image_id
    with ctx.lock():
        ctx.reconcile()
        snap = db.get_snapshot_by_image(ctx.conn, image_id)
        if snap is None or snap["status"] == "deleted":
            raise DevboxError(f"no devbox snapshot {image_id}; see `devbox snapshot list`")
        ctx.provider_for(snap).delete_image(image_id)
        db.mark_snapshot_deleted(ctx.conn, snap["id"])
    emit(ctx.args, {"deleted": image_id, "project": snap["project"]}, f"deleted snapshot {image_id} of {snap['project']}")
    return 0


STATUS_MARK = {admin.OK: "ok  ", admin.WARN: "warn", admin.FAIL: "FAIL"}


def cmd_doctor(ctx: Context) -> int:
    checks = admin.doctor(ctx, resolve_ssh_allow)
    lines = []
    for c in checks:
        lines.append(f"[{STATUS_MARK[c['status']]}] {c['check']}: {c['detail']}")
        if c["fix"] and c["status"] != admin.OK:
            lines.append(f"       fix: {c['fix']}")
    failed = any(c["status"] == admin.FAIL for c in checks)
    emit(ctx.args, {"ok": not failed, "checks": checks}, "\n".join(lines))
    return 1 if failed else 0


def cmd_cleanup(ctx: Context) -> int:
    notes: list[str] = []
    controller = ctx.args.controller
    with ctx.lock():
        if controller:
            plan = admin.foreign_cleanup_plan(ctx, controller, notes)
        else:
            plan = admin.cleanup_plan(ctx, notes)
            notes += admin.foreign_summary(admin.foreign_leftovers(ctx))
        note_lines = [f"note: {n}" for n in notes]
        if not plan:
            emit(ctx.args, {"items": [], "deleted": False, "notes": notes}, "\n".join(["nothing to clean up", *note_lines]))
            return 0
        if not ctx.args.yes:
            lines = ["would delete:"]
            lines += [f"  {i['kind']} {i['name']} ({i['id']}): {i['reason']}" for i in plan]
            lines += note_lines
            lines.append(f"run `devbox cleanup{f' --controller {controller}' if controller else ''} --yes` to delete these")
            emit(ctx.args, {"items": plan, "deleted": False, "notes": notes}, "\n".join(lines))
            return 0
        results = admin.run_cleanup(ctx, plan, ctx.provider.as_controller(controller) if controller else None)
    lines = list(note_lines)
    for r in results:
        state = "deleted" if r["deleted"] else f"FAILED: {r['error']}"
        lines.append(f"{r['kind']} {r['name']} ({r['id']}): {state}")
    failed = any(not r["deleted"] for r in results)
    emit(ctx.args, {"items": results, "deleted": True, "notes": notes}, "\n".join(lines))
    return 1 if failed else 0


def cmd_history(ctx: Context) -> int:
    if ctx.args.name and not db.get_project(ctx.conn, ctx.args.name) and not db.all_servers(ctx.conn, ctx.args.name):
        raise DevboxError(f"unknown project '{ctx.args.name}'")
    if ctx.args.limit is not None and ctx.args.limit < 1:
        raise DevboxError("--limit must be 1 or more")
    data = admin.history(ctx, ctx.args.name, ctx.args.limit)
    lines = []
    if data["servers"]:
        lines.append(f"{'STARTED':<16} {'PROJECT':<14} {'SERVER':<16} {'RAN':>7} {'COST':>7}  ACTIVITY")
    for e in data["servers"]:
        workspace = not providers.capabilities(e["provider"]).has_billing
        where = f"host {e['location']}" if workspace else f"{e['server_type']} {e['location']}"
        counts = e["activity"]
        activity = ", ".join(
            f"{counts[k]} {label}{'s' if counts[k] != 1 else ''}" for k, label in ACTIVITY_LABELS if counts.get(k)
        )
        notes = [e["server_type"].removeprefix("incus container, ")] if workspace and e["server_type"] else []
        if e["restored_from_snapshot"]:
            notes.append(f"from snapshot {e['restored_from_snapshot']}")
        if e["startup"]:
            notes.append(f"up in {startup.duration_label(e['startup']['seconds'])}")
        if e["status"] != "deleted":
            notes.append("running")
        elif counts.get("pause") or counts.get("idle_pause"):
            notes.append("paused" + (" (idle)" if counts.get("idle_pause") else ""))
        tail = activity + (f" [{'; '.join(notes)}]" if notes else "")
        lines.append(
            f"{e['created_at'][:16].replace('T', ' '):<16} {e['project']:<14} {where:<16} "
            f"{costs.duration(e['seconds']):>7} {'free' if workspace else costs.money(e['cost']):>7}  {tail}"
        )
    if data["snapshots"]:
        lines.append("")
        lines.append(f"{'SNAPSHOT':<10} {'PROJECT':<14} {'CREATED':<16} {'SIZE':>6} {'STATUS':<9} {'COST':>7}")
        for sn in data["snapshots"]:
            size = f"{sn['size_gb']:.1f}G" if sn["size_gb"] is not None else "?"
            lines.append(
                f"{sn['image_id']:<10} {sn['project']:<14} {sn['created_at'][:16].replace('T', ' '):<16} "
                f"{size:>6} {sn['status']:<9} {costs.money(sn['cost']):>7}"
            )
    t = data["total"]
    if lines:
        lines.append("")
    lines.append(
        f"total: {costs.money(t['total'])} over {t['servers']} server{'s' if t['servers'] != 1 else ''} "
        f"and {t['snapshots']} snapshot{'s' if t['snapshots'] != 1 else ''}, {costs.duration(t['seconds'])} running"
    )
    emit(ctx.args, data, "\n".join(lines))
    return 0


def cmd_sync(ctx: Context) -> int:
    name = ctx.args.name
    server = ctx.running_server(name)
    project = db.require_project(ctx.conn, name)
    remote = ctx.remote(server)

    def do_sync() -> dict:
        result = remote.sync(project["path"], ctx.manifest(name))
        ctx.event(server, "sync")
        return result

    def describe(result: dict) -> str:
        if result["mode"] == "git":
            return f"synced {result['files']} files, deleted {result['deleted']}"
        return f"synced (warning: {result['warning']})"

    result = do_sync()
    if not ctx.args.watch:
        emit(ctx.args, {"project": name, **result}, describe(result))
        return 0

    if ctx.args.interval <= 0:
        raise DevboxError("--interval must be more than 0")
    root = Path(project["path"])
    print(f"{describe(result)}; watching {root} (Ctrl-C to stop)", file=sys.stderr)

    def on_change(paths: list[str]) -> None:
        shown = ", ".join(paths[:3]) + (f" and {len(paths) - 3} more" if len(paths) > 3 else "")
        r = do_sync()
        stamp = datetime.now().strftime("%H:%M:%S")
        if ctx.args.json:
            print(json.dumps({"at": stamp, "changed": paths, **r}), flush=True)
        else:
            print(f"{stamp} {shown}: {describe(r)}", flush=True)

    try:
        watch.watch(lambda: watch.snapshot(root), on_change, interval=ctx.args.interval)
    except KeyboardInterrupt:
        pass
    return 0


def cmd_pull(ctx: Context) -> int:
    name = ctx.args.name
    server = ctx.running_server(name)
    project = db.require_project(ctx.conn, name)
    root = Path(project["path"])
    remote = ctx.remote(server)

    files = remote.list_files()
    on_server = set(files)
    if ctx.args.paths:
        prefixes = [p.strip("/") for p in ctx.args.paths]
        files = [f for f in files if any(f == p or f.startswith(p + "/") for p in prefixes)]
    elif not ctx.args.all:
        ignored = git_ignored(root, files)
        if ignored:
            files = [f for f in files if f not in ignored]

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    staging = ctx.cfg.state_dir / "pulls" / name / stamp
    n = 1
    while staging.exists():
        n += 1
        staging = staging.with_name(f"{stamp}-{n}")
    pulled = remote.pull(files, staging, root) if files else []
    if not pulled:
        shutil.rmtree(staging, ignore_errors=True)

    entries = [{"path": p, "change": "changed" if (root / p).exists() else "new"} for p in pulled]
    missing = []
    if not ctx.args.paths:
        local = git_files(root) or []
        missing = [f for f in local if f not in on_server and not any(part in PULL_PRUNE for part in Path(f).parts)]
    ctx.event(server, "pull")

    data = {"project": name, "staging": str(staging) if pulled else None, "files": entries, "missing_on_server": missing}
    if not pulled:
        lines = ["no files on the server differ from the local copy"]
    else:
        lines = [f"{len(pulled)} file(s) differ on the server; copied to {staging}"]
        lines += [f"  {e['change']:<8} {e['path']}" for e in entries[:50]]
        if len(entries) > 50:
            lines.append(f"  ... and {len(entries) - 50} more")
        lines.append(f"review with: diff -ru {root} {staging}   (new files show as 'Only in')")
        lines.append(f"apply with:  rsync -a {staging}/ {root}/   (or copy single files)")
    if missing:
        lines.append(f"{len(missing)} local file(s) do not exist on the server (deleted there, or not synced yet):")
        lines += [f"  {m}" for m in missing[:20]]
    emit(ctx.args, data, "\n".join(lines))
    return 0


def parse_port_spec(spec: str) -> tuple[int, int]:
    local, sep, remote_port = spec.partition(":")
    if not sep:
        remote_port = local
    try:
        ports = int(local), int(remote_port)
    except ValueError:
        raise DevboxError(f"invalid port '{spec}': use PORT or LOCAL:REMOTE, e.g. 5432 or 15432:5432")
    if not all(1 <= p <= 65535 for p in ports):
        raise DevboxError(f"invalid port '{spec}'")
    return ports


def cmd_forward(ctx: Context) -> int:
    server = ctx.running_server(ctx.args.name)
    ports = [parse_port_spec(p) for p in ctx.args.ports]
    ctx.event(server, "forward")
    cmd = ctx.remote(server).forward_cmd(ports)
    for local, remote_port in ports:
        print(f"forwarding localhost:{local} -> {ctx.args.name}:{remote_port}", file=sys.stderr)
    print("Ctrl-C to stop", file=sys.stderr)
    try:
        return subprocess.run(cmd).returncode
    except KeyboardInterrupt:
        return 0


# Secrets


def secret_store(ctx: Context, name: str) -> envsecrets.SecretStore:
    return envsecrets.SecretStore(config.config_dir(), name)


def push_secrets(ctx: Context, server, name: str) -> dict[str, int]:
    """Write stored secrets into the server's env files. Returns file -> number of keys."""
    files = secret_store(ctx, name).load()
    remote = ctx.remote(server)
    written = {}
    for path, values in sorted(files.items()):
        existing = remote.read_file(path) or ""
        remote.write_file(path, envsecrets.merge_env(existing, values))
        written[path] = len(values)
    return written


def cmd_secrets_set(ctx: Context) -> int:
    name = ctx.args.name
    db.require_project(ctx.conn, name)
    values = dict(
        envsecrets.parse_assignment(a, f"argument {i}") for i, a in enumerate(ctx.args.assignments, start=1)
    )
    if ctx.args.from_file:
        text = sys.stdin.read() if ctx.args.from_file == "-" else Path(ctx.args.from_file).read_text()
        values = {**envsecrets.parse_env(text), **values}
    if not values:
        raise DevboxError("nothing to set: pass KEY=VALUE or --from-file")
    file = envsecrets.validate_file(ctx.args.file)
    secret_store(ctx, name).set(file, values)
    pushed = None
    server = db.active_server(ctx.conn, name)
    if server and server["status"] == "running" and not ctx.args.no_push:
        pushed = push_secrets(ctx, server, name)
        ctx.event(server, "secrets")
    text = f"stored {len(values)} key(s) for {file}: {', '.join(sorted(values))}"
    if pushed is not None:
        text += "; written to the server"
    emit(ctx.args, {"project": name, "file": file, "keys": sorted(values), "pushed": pushed is not None}, text)
    return 0


def cmd_secrets_list(ctx: Context) -> int:
    name = ctx.args.name
    db.require_project(ctx.conn, name)
    summary = secret_store(ctx, name).summary()
    lines = [f"{f}: {', '.join(keys)}" for f, keys in summary.items()]
    emit(ctx.args, {"project": name, "files": summary}, "\n".join(lines) or f"no secrets stored for {name}")
    return 0


def cmd_secrets_unset(ctx: Context) -> int:
    name = ctx.args.name
    db.require_project(ctx.conn, name)
    file = envsecrets.validate_file(ctx.args.file)
    removed = secret_store(ctx, name).unset(file, ctx.args.keys)
    emit(
        ctx.args, {"project": name, "file": file, "removed": removed},
        f"removed {', '.join(removed) or 'nothing'} from stored secrets for {file} "
        "(the server's env file is unchanged)",
    )
    return 0


def cmd_secrets_push(ctx: Context) -> int:
    server = ctx.running_server(ctx.args.name)
    written = push_secrets(ctx, server, ctx.args.name)
    ctx.event(server, "secrets")
    lines = [f"{path}: {n} key(s) written" for path, n in written.items()]
    emit(ctx.args, {"project": ctx.args.name, "written": written}, "\n".join(lines) or "no secrets stored")
    return 0


# Databases


def pick_database(ctx: Context, project: str, name: str | None) -> dict:
    dbs = db.list_databases(ctx.conn, project)
    if name:
        found = db.get_database(ctx.conn, project, name)
        if not found:
            raise DevboxError(f"{project} has no database '{name}'; see `devbox db list {project}`")
        return found
    if len(dbs) == 1:
        return dbs[0]
    if not dbs:
        raise DevboxError(f"{project} has no databases; add one with `devbox db add {project} NAME --engine ...`")
    raise DevboxError(f"{project} has several databases ({', '.join(d['name'] for d in dbs)}); name one")


def dumps_dir(ctx: Context, project: str) -> Path:
    return ctx.cfg.state_dir / "dumps" / project


def list_dumps(ctx: Context, project: str, database: str | None = None) -> list[dict]:
    folder = dumps_dir(ctx, project)
    if not folder.is_dir():
        return []
    result = []
    for f in sorted(folder.iterdir(), key=lambda p: p.name, reverse=True):
        if not f.is_file() or f.name.endswith(".partial"):
            continue
        db_name = f.name.rsplit("-", 2)[0]
        if database and db_name != database:
            continue
        result.append({"database": db_name, "path": str(f), "bytes": f.stat().st_size, "name": f.name})
    return result


def dump_database(ctx: Context, server, project: str, database: dict, output: Path | None = None) -> dict:
    engine = databases.get_engine(database["engine"])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = output or dumps_dir(ctx, project) / f"{database['name']}-{stamp}.{engine.extension}"
    if output is None:
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        for folder in (dest.parent.parent, dest.parent):
            os.chmod(folder, 0o700)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
    with explain_db_failure(database):
        size = ctx.remote(server).stream_out(engine.dump_command(database["settings"]), dest)
    ctx.event(server, "db_dump")
    return {"database": database["name"], "engine": engine.name, "path": str(dest), "bytes": size}


@contextlib.contextmanager
def explain_db_failure(database: dict):
    try:
        yield
    except DevboxError as e:
        hint = databases.failure_hint(database["settings"], str(e))
        if hint is None:
            raise
        raise DevboxError(f"{e}; {hint}", code=e.code, exit_code=e.exit_code, details=e.details) from e


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def cmd_db_engines(ctx: Context) -> int:
    data = [
        {"engine": e.name, "description": e.description,
         "options": [{"name": o.name, "required": o.required, "default": o.default, "help": o.help} for o in e.options]}
        for e in databases.ENGINES.values()
    ]
    lines = []
    for e in data:
        lines.append(f"{e['engine']}: {e['description']}")
        for o in e["options"]:
            flag = "required" if o["required"] else (f"default {o['default']}" if o["default"] else "optional")
            lines.append(f"  {o['name']:<10} {flag:<16} {o['help']}")
    emit(ctx.args, data, "\n".join(lines))
    return 0


def cmd_db_add(ctx: Context) -> int:
    engine = databases.get_engine(ctx.args.engine)
    settings = engine.validate(databases.parse_options(ctx.args.option or []))
    db.add_database(ctx.conn, ctx.args.name, ctx.args.database, engine.name, settings)
    emit(
        ctx.args, {"project": ctx.args.name, "database": ctx.args.database, "engine": engine.name, "settings": settings},
        f"added {engine.name} database '{ctx.args.database}' to {ctx.args.name} ({engine.describe(settings)})",
    )
    return 0


def cmd_db_list(ctx: Context) -> int:
    name = ctx.args.name
    db.require_project(ctx.conn, name)
    dbs = db.list_databases(ctx.conn, name)
    dumps = list_dumps(ctx, name)
    data = []
    lines = []
    for d in dbs:
        own = [x for x in dumps if x["database"] == d["name"]]
        data.append({**d, "dumps": own})
        engine = databases.get_engine(d["engine"])
        latest = f"latest dump {own[0]['name']} ({human_size(own[0]['bytes'])})" if own else "no dumps"
        lines.append(f"{d['name']}: {d['engine']} ({engine.describe(d['settings'])}), {latest}")
    emit(ctx.args, data, "\n".join(lines) or f"no databases for {name}; see `devbox db engines`")
    return 0


def cmd_db_remove(ctx: Context) -> int:
    db.require_project(ctx.conn, ctx.args.name)
    if not db.remove_database(ctx.conn, ctx.args.name, ctx.args.database):
        raise DevboxError(f"{ctx.args.name} has no database '{ctx.args.database}'")
    emit(ctx.args, {"removed": ctx.args.database}, f"removed database '{ctx.args.database}' (dump files are kept)")
    return 0


def cmd_db_dump(ctx: Context) -> int:
    name = ctx.args.name
    server = ctx.running_server(name)
    database = pick_database(ctx, name, ctx.args.database)
    output = Path(ctx.args.output).expanduser().resolve() if ctx.args.output else None
    result = dump_database(ctx, server, name, database, output)
    emit(ctx.args, result, f"dumped {result['database']} ({human_size(result['bytes'])}) to {result['path']}")
    return 0


def cmd_db_restore(ctx: Context) -> int:
    name = ctx.args.name
    server = ctx.running_server(name)
    database = pick_database(ctx, name, ctx.args.database)
    if ctx.args.file:
        src = Path(ctx.args.file).expanduser().resolve()
        if not src.is_file():
            raise DevboxError(f"{src} does not exist")
    else:
        dumps = list_dumps(ctx, name, database["name"])
        if not dumps:
            raise DevboxError(f"no dumps of '{database['name']}'; pass --file or run `devbox db dump {name}`")
        src = Path(dumps[0]["path"])
    if not ctx.args.yes:
        raise DevboxError(
            f"this replaces the data in '{database['name']}' on the server with {src.name}; "
            "pass --yes to confirm"
        )
    engine = databases.get_engine(database["engine"])
    with explain_db_failure(database):
        ctx.remote(server).stream_in(engine.restore_command(database["settings"]), src)
    ctx.event(server, "db_restore")
    emit(ctx.args, {"database": database["name"], "restored_from": str(src)}, f"restored {database['name']} from {src}")
    return 0


def cmd_exec(ctx: Context) -> int:
    server = ctx.running_server(ctx.args.name)
    script = to_script(ctx.args.cmd)
    remote = ctx.remote(server)

    if ctx.args.keep_alive and not ctx.args.detach:
        raise DevboxError("--keep-alive only applies to --detach (foreground commands always count as running work)")
    if ctx.args.detach:
        if not ctx.args.proc:
            raise DevboxError("--detach needs --name PROC")
        if ctx.args.timeout is not None:
            raise DevboxError("--timeout only applies to foreground commands")
        validate_proc(ctx.args.proc)
        if previews.is_reserved(ctx.args.proc):
            raise DevboxError(f"'{ctx.args.proc}' is reserved for previews; use `devbox expose`")
        remote.start_unit(ctx.args.proc, script, keep_alive=ctx.args.keep_alive)
        ctx.event(server, "exec_detach")
        emit(
            ctx.args,
            {"project": ctx.args.name, "process": ctx.args.proc, "started": True},
            f"started {ctx.args.proc}; follow it with `devbox logs {ctx.args.name} {ctx.args.proc} -f`",
        )
        return 0

    ctx.event(server, "exec")
    result = remote.exec(script, timeout=ctx.args.timeout, capture=ctx.args.json)
    code = EXIT_TIMEOUT if result.timed_out else result.returncode
    if ctx.args.json:
        emit(ctx.args, {
            "exit_code": code,
            "timed_out": result.timed_out,
            "stdout": result.stdout,
            "stderr": result.stderr,
        })
    elif result.timed_out:
        print(
            f"error: timed out after {ctx.args.timeout:g}s; the command was stopped on the server",
            file=sys.stderr,
        )
    return code


def cmd_ps(ctx: Context) -> int:
    server = ctx.running_server(ctx.args.name)
    units = ctx.remote(server).list_units()
    ctx.event(server, "ps")
    lines = [
        f"{u['name']:<20} {u['active']:<10} {u['sub']}{'  (keep-alive)' if u['keep_alive'] else ''}" for u in units
    ]
    emit(ctx.args, units, "\n".join(lines) or "no background processes")
    return 0


def cmd_stop(ctx: Context) -> int:
    server = ctx.running_server(ctx.args.name)
    validate_proc(ctx.args.proc)
    owned = previews_of_unit(ctx, server, ctx.args.proc)
    if owned:
        close_previews(ctx, server, owned)
        stopped = True
    else:
        stopped = ctx.remote(server).stop_unit(ctx.args.proc)
    ctx.event(server, "stop")
    emit(
        ctx.args,
        {"process": ctx.args.proc, "stopped": stopped},
        f"stopped {ctx.args.proc}" if stopped else f"{ctx.args.proc} was not running",
    )
    return 0


def cmd_logs(ctx: Context) -> int:
    server = ctx.running_server(ctx.args.name)
    validate_proc(ctx.args.proc)
    ctx.event(server, "logs")
    return ctx.remote(server).logs(ctx.args.proc, ctx.args.lines, ctx.args.follow)


def previews_of_unit(ctx: Context, server, unit: str) -> list:
    """Previews served by a background process (tunnel or password proxy)."""
    return [r for r in db.previews(ctx.conn, server["id"])
            if r["unit"] == unit or (r["protected"] and previews.auth_unit(r["name"]) == unit)]


class NamedTunnel:
    """The project's Cloudflare tunnel and the zone of its hostnames. With `create=False` the tunnel is
    only looked up (`id` is None if it doesn't exist) until `ensure()` is called."""

    def __init__(self, ctx: Context, project: str, hostname: str, create: bool = True):
        self.cf = previews.Cloudflare(ctx.cfg.cloudflare_token())
        self.zone = self.cf.zone(hostname)
        self.account = self.zone["account"]
        self.name = previews.tunnel_name(ctx.cfg.get_controller_id(), project)
        self.id = self.cf.ensure_tunnel(self.account, self.name) if create else \
            self.cf.find_tunnel(self.account, self.name)

    def ensure(self) -> str:
        if self.id is None:
            self.id = self.cf.ensure_tunnel(self.account, self.name)
        return self.id

    def update(self, rows) -> None:
        self.cf.set_ingress(self.account, self.id, previews.ingress(rows))


def preview_dict(r) -> dict:
    return {k: r[k] for k in ("name", "port", "kind", "url", "hostname", "unit", "proxy_port", "created_at")} \
        | {"protected": bool(r["protected"])}


def preview_owners(ctx: Context) -> dict[str, set[str]]:
    """Hostname labels claimed by every registered project (see previews.label_owners)."""
    opened: dict[str, list[str]] = {}
    for s in db.active_servers(ctx.conn):
        opened.setdefault(s["project"], []).extend(r["name"] for r in db.previews(ctx.conn, s["id"]))
    return previews.label_owners([p["name"] for p in db.list_projects(ctx.conn)], opened)


def check_hostname_unclaimed(ctx: Context, project: str, preview: str) -> None:
    other = previews.claimed_by_other(project, preview, preview_owners(ctx))
    if other:
        raise DevboxError(
            f"the hostname label '{previews.label(project, preview)}' is also what project '{other}' uses "
            f"(`<project>` or `<project>-<preview>`); use another preview name for {project} so every workspace "
            "keeps its own stable URL")


def write_preview_env(ctx: Context, server) -> dict[str, str]:
    """Tell the app its preview URLs (previews.ENV_FILE); rewritten from scratch every time."""
    values = previews.env(server["project"], ctx.cfg.preview_domain, db.previews(ctx.conn, server["id"]),
                          preview_owners(ctx) if ctx.cfg.preview_domain else None)
    ctx.remote(server).write_file(previews.ENV_FILE, previews.env_script(values), mode="644")
    return values


def close_previews(ctx: Context, server, rows) -> None:
    remote = ctx.remote(server)
    for r in rows:
        if r["kind"] == "quick":
            remote.stop_unit(r["unit"])
        if r["protected"]:
            remote.stop_unit(previews.auth_unit(r["name"]))
    db.remove_previews(ctx.conn, server["id"], [r["name"] for r in rows])
    named = [r for r in rows if r["kind"] == "named"]
    if named:
        remaining = [r for r in db.previews(ctx.conn, server["id"]) if r["kind"] == "named"]
        if not remaining:
            remote.stop_unit(previews.NAMED_UNIT)
        try:
            NamedTunnel(ctx, server["project"], named[0]["hostname"]).update(remaining)
        except DevboxError as e:
            # The hostname is already unserved: nothing on the server listens for it.
            print(f"warning: could not update the Cloudflare tunnel's routes: {e}", file=sys.stderr)
    write_preview_env(ctx, server)


def cmd_expose(ctx: Context) -> int:
    name = ctx.args.name
    port = ctx.args.port
    preview = ctx.args.preview or previews.DEFAULT
    previews.validate_name(preview)
    if not 1 <= port <= 65535:
        raise DevboxError(f"invalid port {port}")
    path = ctx.args.wait_for
    if path is not None and not path.startswith("/"):
        raise DevboxError(f"--wait-for takes a path on the app, like /health (got '{path}')")
    wait = config.parse_duration(ctx.args.wait_timeout)
    if wait is None:
        raise DevboxError("--wait-timeout can't be off")
    domain = None if ctx.args.quick else ctx.cfg.preview_domain
    server = ctx.running_server(name)
    remote = ctx.remote(server)
    ctx.event(server, "expose")

    health = None
    if path is not None:
        ok, code = remote.wait_http(port, path, wait.total_seconds())
        if not ok:
            raise DevboxError(
                f"http://localhost:{port}{path} on the server did not answer with 2xx/3xx within "
                f"{ctx.args.wait_timeout} (last status: {code}); the preview was not opened. "
                f"Check the app with `devbox ps {name}` and `devbox logs {name} PROC`"
            )
        health = {"path": path, "status": int(code)}

    tunnel = None
    if domain:
        # Refuse a hostname with someone else's DNS record before creating anything for it.
        host = previews.hostname(name, preview, domain)
        check_hostname_unclaimed(ctx, name, preview)
        tunnel = NamedTunnel(ctx, name, host, create=False)
        tunnel.cf.check_hostname(tunnel.zone["id"], host, tunnel.id)

    old = next((r for r in db.previews(ctx.conn, server["id"]) if r["name"] == preview), None)
    auth = None
    proxy_port = None
    if ctx.args.protect:
        auth = previews.credentials(ctx.cfg.state_dir, name)
        proxy_port = remote.start_auth_proxy(previews.auth_unit(preview), port, auth["password"])
    elif old and old["protected"]:
        remote.stop_unit(previews.auth_unit(preview))
    target = proxy_port or port

    warnings = []
    fields = {"port": port, "protected": int(bool(auth)), "proxy_port": proxy_port}
    if tunnel:
        if host.count(".") - tunnel.zone["name"].count(".") > 1:
            warnings.append(f"{host} is more than one level below {tunnel.zone['name']}; Cloudflare's free "
                            f"certificate doesn't cover it, so HTTPS fails without an Advanced Certificate")
        tunnel.cf.route_dns(tunnel.zone["id"], host, tunnel.ensure())
        if old and old["kind"] == "quick":
            remote.stop_unit(old["unit"])
        others = [dict(r) for r in db.previews(ctx.conn, server["id"]) if r["name"] != preview]
        new = {"name": preview, "kind": "named", "hostname": host, **fields}
        tunnel.update(others + [new])
        remote.start_named_tunnel(previews.NAMED_UNIT, tunnel.cf.tunnel_token(tunnel.account, tunnel.id))
        url = f"https://{host}"
        db.set_preview(ctx.conn, server["id"], preview, kind="named", url=url, hostname=host,
                       unit=previews.NAMED_UNIT, **fields)
    else:
        unit = previews.quick_unit(preview)
        url = remote.start_tunnel(target, unit)
        was_named = old is not None and old["kind"] == "named"
        db.set_preview(ctx.conn, server["id"], preview, kind="quick", url=url, unit=unit, **fields)
        if was_named:
            remaining = [r for r in db.previews(ctx.conn, server["id"]) if r["kind"] == "named"]
            if not remaining:
                remote.stop_unit(previews.NAMED_UNIT)
            NamedTunnel(ctx, name, old["hostname"]).update(remaining)

    env = write_preview_env(ctx, server)
    data = {"project": name, "name": preview, "port": port, "url": url, "kind": "named" if domain else "quick",
            "protected": bool(auth), "auth": auth, "health": health, "warnings": warnings, "preview_env": env}
    text = [url]
    if auth:
        text.append(f"  password protected: user {auth['user']}, password {auth['password']}")
    if health:
        text.append(f"  {path} answered {code}")
    if not domain:
        text.append("  this URL changes whenever the tunnel restarts" + (
            "; set preview_domain in config for stable URLs" if not ctx.cfg.preview_domain else ""))
    var = next(k for k, v in env.items() if v == url and k.startswith("DEVBOX_PREVIEW_URL"))
    text.append(f"  ${var} has this URL for processes started from now on"
                + ("" if domain else "; restart the app if it needs it"))
    text += [f"warning: {w}" for w in warnings]
    emit(ctx.args, data, "\n".join(text))
    return 0


def cmd_unexpose(ctx: Context) -> int:
    name = ctx.args.name
    server = ctx.running_server(name)
    rows = db.previews(ctx.conn, server["id"])
    if ctx.args.preview:
        unknown = set(ctx.args.preview) - {r["name"] for r in rows}
        if unknown:
            raise DevboxError(f"no preview named {', '.join(sorted(unknown))} (see `devbox status {name}`)")
        rows = [r for r in rows if r["name"] in ctx.args.preview]
    close_previews(ctx, server, rows)
    ctx.event(server, "stop")
    closed = [r["name"] for r in rows]
    emit(ctx.args, {"project": name, "closed": closed},
         f"closed {', '.join(closed)}" if closed else f"{name} has no previews")
    return 0


def cmd_ssh(ctx: Context) -> int:
    server = ctx.running_server(ctx.args.name)
    remote = ctx.remote(server)
    ctx.event(server, "ssh")
    cmd = remote.ssh_cmd(tty=True)
    os.execvp(cmd[0], cmd)


# Own hosts and workspaces (Incus containers)


def cmd_host_add(ctx: Context) -> int:
    a = ctx.args
    hosts.validate_host_name(a.name)
    hosts.validate_ssh_target(a.ssh)
    if db.get_host(ctx.conn, a.name):
        raise DevboxError(f"host '{a.name}' already exists; `devbox host remove {a.name}` first to change it")
    key = Path(a.key).expanduser().resolve() if a.key else None
    if key is not None and not key.is_file():
        raise DevboxError(f"SSH key {key} does not exist")
    host_key = hosts.scan_host_key(a.ssh)
    print_fp = hosts.fingerprint(host_key)
    if a.fingerprint:
        if a.fingerprint != print_fp:
            raise DevboxError(f"{a.ssh} presented {print_fp}, not the expected {a.fingerprint}; nothing was pinned")
    elif not a.yes:
        text = f"{a.ssh} presents host key {host_key.split()[0]} {print_fp}"
        if not sys.stdin.isatty() or a.json:
            raise DevboxError(
                f"{text}. Compare it with the key on the machine (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`), "
                f"then run again with --fingerprint {print_fp} (or --yes to pin it as shown)")
        print(text, file=sys.stderr)
        if input("Pin this host key? [y/N] ").strip().lower() not in ("y", "yes"):
            raise DevboxError("host key not confirmed; nothing was added")
    db.add_host(ctx.conn, a.name, a.ssh, str(key) if key else None, host_key, print_fp)
    host = hosts.Host.from_row(db.get_host(ctx.conn, a.name))
    note = None
    try:
        ctx.ssh.shell(host).run("true", timeout=30)
    except DevboxError as e:
        note = f"added, but the host did not accept a login yet: {e}"
    steps = ([f"fix SSH access to {a.ssh} (the host key is pinned, the login failed), then `devbox host list`"] if note else
             [f"`devbox host bootstrap {a.name}` shows what the host needs for workspaces (nothing changes without --yes)",
              f"then `devbox up PROJECT --host {a.name}` starts a project in its own container there"])
    data = {"name": a.name, "ssh": a.ssh, "fingerprint": print_fp, "host_key_type": host.key_type, "warning": note,
            "reachable": note is None, "next": {"steps": steps}}
    text = [f"added host {a.name} ({a.ssh}), pinned {host.key_type} {print_fp}"]
    if note:
        text.append(f"warning: {note}")
    text += guidance_lines(data["next"])
    emit(a, data, "\n".join(text))
    return 0


def cmd_host_list(ctx: Context) -> int:
    rows = []
    for r in db.list_hosts(ctx.conn):
        rows.append({"name": r["name"], "ssh": r["ssh"], "key": r["key"], "fingerprint": r["fingerprint"],
                     "workspaces": [s["project"] for s in db.servers_on_host(ctx.conn, r["name"])]})
    lines = [f"{r['name']:<16} {r['ssh']:<30} {r['fingerprint']}  workspaces: {', '.join(r['workspaces']) or 'none'}"
             for r in rows]
    emit(ctx.args, rows, "\n".join(lines) or "no hosts; add one with `devbox host add NAME --ssh USER@HOST`")
    return 0


def guard_workspace_databases(ctx: Context, host: str, workspaces) -> list[dict]:
    """The `down` safeguard for `host remove --force`: it deletes every workspace and its databases.

    Refuses (before anything is deleted) while a registered database has no dump, unless --no-dump; with --dump
    the databases are dumped first. Returns the dumps made.
    """
    if getattr(ctx.args, "no_dump", False):
        return []
    dumps: list[dict] = []
    if getattr(ctx.args, "dump", False):
        for w in workspaces:
            if not db.list_databases(ctx.conn, w["project"]):
                continue
            if w["status"] != "running" or w["power"] in POWERED_DOWN:
                raise DevboxError(f"workspace {w['provider_id']} is not running, so its databases cannot be dumped: "
                                  f"`devbox up {w['project']}` starts it, or --no-dump deletes it anyway")
        for w in workspaces:
            if db.list_databases(ctx.conn, w["project"]):
                dumps += dump_all_databases(ctx, w, w["project"])
        return dumps
    stale = {w["project"]: unsaved_databases(ctx, w) for w in workspaces}
    stale = {p: names for p, names in stale.items() if names}
    if stale:
        what = "; ".join(f"{p}: {', '.join(names)}" for p, names in stale.items())
        raise DevboxError(
            f"host {host} has workspaces with databases that have no dump since the workspace was last used ({what}), "
            f"and --force deletes their data: `devbox host remove {host} --force --dump` dumps first, "
            f"`devbox pause PROJECT` keeps a workspace, or --no-dump deletes the data anyway")
    return []


def cmd_host_remove(ctx: Context) -> int:
    name = ctx.args.name
    with contextlib.ExitStack() as locks:
        # No `up` or `down` of a workspace on this host runs while it is removed (project locks, in name order,
        # before the state lock).
        for project in sorted(w["project"] for w in db.servers_on_host(ctx.conn, name)):
            locks.enter_context(ctx.project_lock(project))
        return remove_host_locked(ctx)


def remove_host_locked(ctx: Context) -> int:
    name = ctx.args.name
    with ctx.lock():
        if db.get_host(ctx.conn, name) is None:
            raise DevboxError(f"unknown host '{name}'")
        workspaces = db.servers_on_host(ctx.conn, name)
        removed = []
        dumps: list[dict] = []
        if workspaces:
            projects = ", ".join(w["project"] for w in workspaces)
            if not ctx.args.force:
                raise DevboxError(
                    f"host {name} still has workspaces ({projects}): `devbox down PROJECT` removes each, or "
                    f"--force deletes them all now (the machine itself is never touched)")
            dumps = guard_workspace_databases(ctx, name, workspaces)
            try:
                incus_ = ctx.incus(ctx.ssh.ensure_host(name))
            except DevboxError as e:
                # The machine is gone or unreachable: --force still lets the registry forget it.
                incus_ = None
                print(f"warning: host {name} is unreachable ({e}); forgetting its workspaces without deleting "
                      "their containers, which stay on the machine if it still exists", file=sys.stderr)
            for w in workspaces:
                if incus_ is not None:
                    incus_.delete(w["provider_id"])
                ctx.event(w, "down")
                db.mark_deleted(ctx.conn, w["id"])
                ctx.known_hosts(w).unlink(missing_ok=True)
                ctx.manifest(w["project"]).unlink(missing_ok=True)
                removed.append(w["project"])
        images = []
        try:  # the cached base images are devbox's own; they are of no use without the registry entry
            if workspaces and incus_ is None:
                raise DevboxError("host unreachable")
            inc = ctx.incus(ctx.ssh.ensure_host(name))
            for img in inc.base_images():
                inc.delete_base_image(img["fingerprint"])
                images.append(img["alias"])
        except DevboxError as e:
            print(f"warning: could not remove the cached base image from host {name}: {e}", file=sys.stderr)
        db.remove_host(ctx.conn, name)
        (ctx.cfg.state_dir / "known_hosts" / f"host-{name}").unlink(missing_ok=True)
    emit(ctx.args, {"host": name, "deleted_workspaces": removed, "deleted_base_images": images, "dumps": dumps},
         "\n".join(f"dumped {d['database']} ({human_size(d['bytes'])}) to {d['path']}" for d in dumps)
         + ("\n" if dumps else "")
         + f"removed host {name} from devbox" + (f"; deleted workspaces {', '.join(removed)}" if removed else "")
         + (f"; deleted cached base image {', '.join(images)}" if images else "")
         + " (the machine was not touched)")
    return 0


def bootstrap_next(name: str, plan: "hosts.Plan", applied: bool, zabbly: bool) -> dict:
    if plan.blockers:
        return {"steps": [f"fix what is blocked above, then run `devbox host bootstrap {name}` again"]}
    if plan.steps:
        flag = " --zabbly" if zabbly else ""
        return {"steps": [f"check the plan, then `devbox host bootstrap {name}{flag} --yes` applies it"]}
    steps = [f"`devbox up PROJECT --host {name}` starts a project in its own container on {name}"]
    return {"steps": steps}


def base_image_rebuild_note(ctx: Context, host, plan: "hosts.Plan") -> str | None:
    """After Incus was installed or upgraded: the cached base image no longer matches (the Incus version is part
    of its key), so the next `up` on the host builds it again."""
    if not any(step["id"] in ("upgrade-incus", "install-incus") for step in plan.steps):
        return None
    try:
        images = ctx.incus(host).base_images()
    except DevboxError:
        return None
    if not images:
        return None
    return (f"the cached base image on host {host.name} is for the old Incus version; the next `devbox up PROJECT "
            f"--host {host.name}` builds it again, so that start is a cold one (about 1 to 3 minutes). After that "
            "workspaces start from the new image in about 30 seconds")


def cmd_host_bootstrap(ctx: Context) -> int:
    name = ctx.args.name
    zabbly = ctx.args.zabbly
    host = ctx.ssh.host(name)
    shell = ctx.ssh.shell(host)
    plan = hosts.make_plan(name, hosts.collect_facts(shell), zabbly=zabbly)
    if ctx.args.yes and not plan.nothing_to_do and not plan.blockers:
        for line in plan.lines():
            print(line, file=sys.stderr)
        facts = hosts.apply_plan(shell, plan, say=lambda m: print(f"{m}...", file=sys.stderr))
        after = hosts.make_plan(name, facts, zabbly=zabbly)
        nxt = bootstrap_next(name, after, True, zabbly)
        rebuild = base_image_rebuild_note(ctx, host, plan)
        emit(ctx.args, {"applied": True, "plan": plan.as_dict(), "after": after.as_dict(), "next": nxt,
                        "base_image_note": rebuild},
             "\n".join(["applied", *after.lines(), *([f"  note: {rebuild}"] if rebuild else []), *guidance_lines(nxt)]))
        return 1 if after.blockers or after.steps else 0
    nxt = bootstrap_next(name, plan, False, zabbly)
    data = {"applied": False, **plan.as_dict(), "next": nxt}
    lines = plan.lines()
    if plan.blockers:
        emit(ctx.args, data, "\n".join(lines + guidance_lines(nxt)))
        return 1
    if not plan.nothing_to_do:
        lines.append(f"nothing was changed; run `devbox host bootstrap {name}{' --zabbly' if zabbly else ''} --yes` "
                     "to apply this plan")
    else:
        lines += guidance_lines(nxt)
    emit(ctx.args, data, "\n".join(lines))
    return 0


def workspace_limits(ctx: Context, server=None) -> tuple[int, str]:
    a = ctx.args
    return a.cpus or ctx.cfg.incus_cpus, a.memory or ctx.cfg.incus_memory


def limits_label(cpus, memory, isolated: bool = False) -> str:
    return f"incus container, {cpus} cpu, {memory}" + (", isolated" if isolated else "")


def cmd_up_workspace(ctx: Context, project, host_name: str | None) -> int:
    if ctx.args.require_snapshot:
        raise DevboxError("`resume` restores a Hetzner snapshot; workspaces on your own hosts are paused with `pause` "
                          "and started again with `up`")
    if ctx.args.memory and not config.MEMORY_RE.match(ctx.args.memory):
        raise DevboxError(f"invalid --memory '{ctx.args.memory}': use a size like 4GiB or 512MiB")
    limit_label, limit = startup_limit(ctx, project)
    state = {"server_id": None, "created": False, "snapshot": None}
    # Only this project is locked for the whole startup; the state lock is taken for short registry sections, so
    # workspaces of different projects start in parallel.
    with ctx.project_lock(project["name"]):
        # The startup clock starts once this command holds the project lock, not while it waits for another `up`.
        deadline = startup.Deadline(limit)
        progress = startup.Progress(deadline)
        try:
            result = bring_up_workspace(ctx, project, host_name, deadline, progress, state)
        except (DevboxError, KeyboardInterrupt) as e:
            if isinstance(e, DevboxError) and not isinstance(e, (startup.StageTimeout, startup.StageFailed)) \
                    and state["server_id"] is None:
                raise
            raise workspace_failure(ctx, e, state, deadline, progress, limit_label)
    return report_up(ctx, result, deadline)


def bring_up_workspace(ctx: Context, project, host_name: str | None, deadline: "startup.Deadline",
                       progress: "startup.Progress", state: dict) -> dict:
    """`up` for a workspace: check the host, create or start the container, set it up, sync.

    The caller holds the project lock. The state lock is taken only for registry sections; the base image
    lock is held while this workspace builds the host's base image.
    """
    with contextlib.ExitStack() as stack:
        return _bring_up_workspace(ctx, project, host_name, deadline, progress, state, stack)


RUNC_WARNING = ("Docker needed the runc 1.2.3 workaround on this host's Incus; "
                "`devbox host bootstrap {host} --zabbly` plans a newer Incus")


def wait_for_base_image(ctx: Context, stack: contextlib.ExitStack, inc, host_name: str, cache_alias: str,
                        deadline: "startup.Deadline", progress: "startup.Progress") -> None:
    """Called when the host has no base image for this setup. Either another `up` is building it (wait for
    it, then the caller finds it), or this one builds it: say so and keep the base image lock until done."""
    stack.enter_context(ctx.base_image_lock(host_name, deadline, "create", progress.say))
    if inc.has_base(cache_alias):
        stack.close()  # built by the one we waited for: nobody needs the lock now
        return
    outdated = [i["alias"] for i in inc.base_images()]
    if outdated:
        progress.say(f"The cached base image on host {host_name} is outdated (the Incus version or devbox's setup "
                     "changed since it was built); rebuilding it, so this start is a cold one, about 1 to 3 minutes. "
                     "Later workspaces on this host start from the new image")
    else:
        progress.say(f"Host {host_name} has no cached base image yet; this workspace builds it, so this start is a "
                     "cold one, about 1 to 3 minutes. Later workspaces on this host start from it in about 30 seconds")


def _bring_up_workspace(ctx: Context, project, host_name: str | None, deadline: "startup.Deadline",
                        progress: "startup.Progress", state: dict, stack: contextlib.ExitStack) -> dict:
    name = project["name"]
    cfg = ctx.cfg
    warnings: list[str] = []
    progress.step("prepare", "Checking host...")
    server = db.active_server(ctx.conn, name)
    if server is not None:
        if not ctx.is_workspace(server):
            raise DevboxError(f"{name} has a {server['provider']} server; `devbox down {name}` before using --host")
        if host_name and host_name != server["host"]:
            raise DevboxError(f"{name} already runs on host {server['host']}; `devbox down {name}` first to move it")
        host_name = server["host"]
    host = ctx.ssh.ensure_host(host_name)
    inc = ctx.incus(host)
    warnings += ctx.reconcile_host(host_name, locked=True)
    server = db.active_server(ctx.conn, name)
    cname = incus.container_name(name)
    container = inc.get(cname)
    if container is not None and (container.get("config") or {}).get(incus.PROJECT) != name:
        raise DevboxError(f"container {cname} on host {host_name} belongs to another project; devbox does not reuse it")
    cpus, memory = workspace_limits(ctx)
    if container is not None:  # an existing workspace keeps the limits it has unless --cpus/--memory say otherwise
        current = incus.Incus.limits(container)
        cpus = ctx.args.cpus or (int(current["cpus"]) if str(current["cpus"] or "").isdigit() else cpus)
        memory = ctx.args.memory or current["memory"] or memory
    isolate = ctx.args.isolate if ctx.args.isolate is not None else (
        incus.Incus.isolated(container) if container is not None else cfg.incus_isolate)
    label = limits_label(cpus, memory, isolate)
    created = False
    powered_on = False
    image_cache = "off"
    cache_alias = None
    if cfg.incus_image_cache:
        cache_alias = incus.base_alias(cfg.incus_image, inc.version())

    needs_provisioning = server is None or server["status"] != "running"
    if cache_alias and needs_provisioning and not inc.has_base(cache_alias):
        progress.step("create", "Checking the cached base image...")
        wait_for_base_image(ctx, stack, inc, host_name, cache_alias, deadline, progress)

    if server is None:
        progress.step("create", f"Creating workspace {cname} on host {host_name}: {cpus} cpu, {memory}")
        if container is None:
            base = cache_alias if cache_alias and inc.has_base(cache_alias) else None
            if base:
                image_cache = "hit"
                progress.say("Starting from the cached base image")
                if inc.base_workaround(base):
                    warnings.append(RUNC_WARNING.format(host=host_name))
            inc.create(cname, name, cfg.incus_image, cpus, memory, isolate=isolate, base=base)
        else:
            progress.say(f"Reusing container {cname} left by an earlier run")
            inc.set_limits(cname, ctx.args.cpus, ctx.args.memory)
            if ctx.args.isolate is not None:
                inc.set_isolation(cname, isolate)
        ctx.manifest(name).unlink(missing_ok=True)  # a new container has none of the synced files
        with ctx.lock():
            server_id = db.insert_server(
                ctx.conn, name, cname, "creating", power="running", server_type=label, location=host_name,
                provider=SSH_PROVIDER, host=host_name)
        state.update(server_id=server_id, created=True)
        server = db.get_server(ctx.conn, server_id)
        created = True
        ctx.event(server, "create")
        progress.say(f"Workspace {cname} created")
    else:
        state["server_id"] = server["id"]
        if container is None:
            raise DevboxError(f"workspace {cname} is gone from host {host_name}; `devbox down {name}` clears it, "
                              f"then `devbox up {name} --host {host_name}` creates a new one")
        if server["setup_error"]:
            progress.say(f"Retrying setup of workspace {cname} (failed before at {server['setup_stage']})")
        if container.get("status") != "Running":
            progress.step("power-on", f"Starting workspace {cname}...")
            inc.start(cname)
            powered_on = True
        if ctx.args.cpus or ctx.args.memory:
            inc.set_limits(cname, ctx.args.cpus, ctx.args.memory)
        if ctx.args.isolate is not None and ctx.args.isolate != inc.isolated(container):
            inc.set_isolation(cname, isolate)
            progress.say(f"Network isolation {'on' if isolate else 'off'} for {cname}")
        if (ctx.args.cpus or ctx.args.memory or ctx.args.isolate is not None) and label != server["server_type"]:
            db.update_server(ctx.conn, server["id"], server_type=label)
            progress.say(f"Workspace settings changed: {label.removeprefix('incus container, ')}")

    ip = inc.wait_ipv4(cname, deadline.bound("ssh", 60))
    db.update_server(ctx.conn, server["id"], ip=ip, power="running")
    server = db.get_server(ctx.conn, server["id"])

    needs_setup = server["status"] != "running"
    if needs_setup:
        progress.step("cloud-init", "Setting up the workspace (sshd, docker, mise, cloudflared)...")
        host_private, host_public = generate_host_key()
        public_key = ensure_local_ssh_key(cfg.ssh_key)
        db.update_server(ctx.conn, server["id"], host_key=host_public)
        publish_as = cache_alias if cache_alias and image_cache != "hit" and not inc.has_base(cache_alias) else None
        provisioned = inc.provision(cname, public_key, host_private, host_public, say=progress.say,
                                    bound=lambda: deadline.bound("cloud-init", 900), publish_as=publish_as,
                                    publish_ok=lambda: deadline.remaining() >= PUBLISH_MIN_SECONDS)
        stack.close()  # the base image (if this one built it) is published: other `up`s can start from it
        if provisioned["published"]:
            image_cache = "published"
        if provisioned["workaround"]:
            warnings.append(RUNC_WARNING.format(host=host_name))
        server = db.get_server(ctx.conn, server["id"])
    remote = ctx.remote(server)
    remote.wait_ssh(deadline, progress)
    if needs_setup:
        remote.verify_tools(deadline, progress)
    db.update_server(ctx.conn, server["id"], status="running", power="running", setup_stage=None, setup_error=None)

    progress.step("sync", "Syncing code...")
    sync = remote.sync(project["path"], ctx.manifest(name), timeout=deadline.bound("sync", deadline.remaining()))
    if sync["warning"]:
        warnings.append(sync["warning"])
    cancelled_stop = db.get_server(ctx.conn, server["id"])["stop_action"]
    ctx.event(server, "up")
    ctx.event(server, "sync")
    progress.step("secrets", "Writing secrets...") if secret_store(ctx, name).load() else None
    deadline.check("secrets")
    secrets_written = push_secrets(ctx, server, name)
    preview_env = write_preview_env(ctx, server)
    progress.say("Ready")
    stages = progress.stage_seconds()
    state_name = "new" if created or needs_setup else ("powered-on" if powered_on else "running")
    if created or powered_on or needs_setup:
        kind = "create" if created or needs_setup else "power-on"
        db.update_server(ctx.conn, server["id"], startup=json.dumps(
            {"kind": kind, "seconds": round(deadline.elapsed(), 1), "stages": stages}))
    return {
        "project": project, "server": db.active_server(ctx.conn, name), "created": created,
        "powered_on": powered_on, "snapshot": None, "offer": None, "warnings": warnings,
        "secrets_written": secrets_written, "cancelled_stop": cancelled_stop, "stages": stages,
        "preview_env": preview_env, "state": state_name, "other_servers": [], "image_cache": image_cache,
    }


def workspace_failure(ctx: Context, exc, state: dict, deadline, progress, limit_label: str) -> DevboxError:
    """Record a failed or interrupted workspace `up` and explain; the container is kept so `up` can retry."""
    interrupted = isinstance(exc, KeyboardInterrupt)
    timed_out = isinstance(exc, startup.StageTimeout)
    stage = getattr(exc, "stage", None) or progress.stage
    name = ctx.args.name
    reason = startup.redact("interrupted (Ctrl-C)" if interrupted else str(exc), project_secret_values(name))
    code = "interrupted" if interrupted else ("startup_timeout" if timed_out else "startup_failed")
    exit_code = startup.EXIT_INTERRUPTED if interrupted else (startup.EXIT_TIMEOUT if timed_out else 1)
    server = db.get_server(ctx.conn, state["server_id"]) if state["server_id"] else None
    what = "timed out" if timed_out else ("interrupted" if interrupted else "failed")
    lines = [f"Startup {what} during {stage} after {startup.duration_label(deadline.elapsed())}"
             + (f" (limit: {limit_label})" if timed_out else ""), f"  reason: {reason}", "", f"Project: {name}"]
    if server is not None:
        if server["status"] != "running":
            db.update_server(ctx.conn, server["id"], setup_stage=stage, setup_error=reason[:500])
        ctx.event(server, "setup_failed")
        lines += [f"Workspace: {server['provider_id']} on host {server['host']} (kept)", "",
                  f"Retry startup: devbox up {name}", f"Delete workspace: devbox down {name}"]
    else:
        lines.append("Workspace: none was created")
    details = {"code": code, "stage": stage, "elapsed_seconds": round(deadline.elapsed(), 1),
               "limit_seconds": deadline.limit, "stages": progress.stage_seconds(), "project": name,
               "server_id": server["provider_id"] if server else None, "server_retained": bool(server),
               "billable": False}
    return DevboxError("\n".join(lines), code=code, exit_code=exit_code, details=details)


def take_down_workspace(ctx: Context, server, pause: bool, event: str) -> dict:
    """Stop (pause) or delete a workspace container. Never touches containers devbox did not create."""
    name = server["project"]
    inc = ctx.incus(ctx.ssh.ensure_host(server["host"]))
    if pause:
        inc.stop(server["provider_id"])
        db.update_server(ctx.conn, server["id"], power="off")
        ctx.event(server, event)
    else:
        inc.delete(server["provider_id"])
        ctx.event(server, event)
        db.mark_deleted(ctx.conn, server["id"])
        ctx.known_hosts(server).unlink(missing_ok=True)
        ctx.manifest(name).unlink(missing_ok=True)
    return {"server": row(db.get_server(ctx.conn, server["id"])), "host": server["host"],
            "workspace": server["provider_id"], "paused": pause}


def workspace_down_lines(ctx: Context, server, pause: bool, dumps: list) -> list[str]:
    ws, host = server["provider_id"], server["host"]
    if pause:
        lines = [f"paused workspace {ws} on host {host}: container stopped, files and volumes kept"]
    else:
        lines = [f"deleted workspace {ws} on host {host}; its files, Docker volumes and databases are gone"]
    return lines + [f"  dumped {d['database']} ({human_size(d['bytes'])}) to {d['path']}" for d in dumps]


def workspace_down_guidance(name: str, paused: bool) -> dict:
    return {
        "steps": [f"if you learned anything about running {name}, update the notes: "
                  f"`devbox project notes {name} --set-file -`"],
        "tell_user": (f"{name} is paused; `devbox up {name}` starts it again with its files" if paused else
                      f"{name} is deleted; `devbox up {name} --host HOST` creates a clean workspace"),
    }


DESCRIPTION = "Disposable dev servers for coding agents, on your own Hetzner Cloud account."
DOCS_URL = "https://github.com/banjo/devbox/tree/main/docs"
EXAMPLE_CONFIG_URL = "https://github.com/banjo/devbox/blob/main/examples/config.toml"
# How `devbox --help` groups the commands. Every command must be in exactly one group.
COMMAND_GROUPS = [
    ("Projects", ["project"]),
    ("Servers", ["server-types", "up", "resume", "status", "pause", "down", "touch"]),
    ("Own hosts", ["host"]),
    ("Code and commands", ["sync", "pull", "exec", "ps", "logs", "stop", "forward", "ssh"]),
    ("Previews", ["expose", "unexpose"]),
    ("Data", ["secrets", "db", "snapshot"]),
    ("Costs", ["costs", "history"]),
    ("Idle shutdown", ["idle-check", "autostop"]),
    ("Maintenance", ["doctor", "cleanup"]),
]
CONFIG_HELP = [
    ("hcloud_token_file", "file with the Hetzner Cloud API token (or set HCLOUD_TOKEN)"),
    ("server_type, location", "defaults for new servers (otherwise the project's last choice)"),
    ("max_servers", "servers running at once before `up` refuses another (default 1, 0 = no limit)"),
    ("idle_timeout, idle_action", "when idle servers are paused or deleted (default 8h, pause)"),
    ("snapshot_max_age", "delete snapshots older than this, e.g. 30d (default off)"),
    ("monthly_budget, budget_action", "monthly spending limit in EUR, warn or block"),
    ("preview_domain", "stable preview URLs on your own domain"),
]


def describe(help: str) -> str:
    """A command's one-line help as the description on its own --help page."""
    return help[0].upper() + help[1:] + "."


def help_columns(rows: list[tuple[str, str]], indent: int = 2, width: int | None = None) -> list[str]:
    """`  name   text` rows, with text wrapped to the terminal and aligned under itself."""
    width = width or max(len(name) for name, _ in rows) + 2
    total = max(60, min(shutil.get_terminal_size().columns, 120) - 2)
    lines = []
    for name, text in rows:
        lines += textwrap.wrap(text, width=total, initial_indent=" " * indent + f"{name:<{width}}",
                               subsequent_indent=" " * (indent + width)) or [" " * indent + name]
    return lines


def command_list(helps: dict[str, str]) -> str:
    grouped = [name for _, names in COMMAND_GROUPS for name in names]
    if sorted(grouped) != sorted(helps):
        raise AssertionError(f"COMMAND_GROUPS and the registered commands differ: {sorted(set(grouped) ^ set(helps))}")
    lines = []
    width = max(map(len, helps)) + 2
    for title, names in COMMAND_GROUPS:
        lines.append(f"{title.lower()}:")
        lines += help_columns([(name, helps[name]) for name in names], width=width)
        lines.append("")
    return "\n".join(lines).rstrip()


def config_epilog() -> str:
    lines = [f"config: {config.config_dir() / 'config.toml'}"]
    lines += help_columns(CONFIG_HELP)
    lines += [
        f"  every setting: {EXAMPLE_CONFIG_URL}",
        "",
        f"docs: {DOCS_URL}",
        "`devbox COMMAND --help` shows a command's options; every command accepts --json.",
    ]
    return "\n".join(lines)


def build_parser(json_errors: bool = False) -> argparse.ArgumentParser:
    class Parser(argparse.ArgumentParser):
        # Subparsers are created with the same class, so usage errors are JSON at every level.
        def error(self, message):
            if not json_errors:
                super().error(message)
            print(json.dumps({"error": message, "code": "usage"}))
            sys.exit(2)

    # `--json` is accepted before or after any (sub)command. Its default must stay
    # SUPPRESS: the action is shared by every parser, and a real default would let
    # each subparser reset a `--json` given earlier. `main` fills in False.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="JSON output (before or after the command)")

    parser = Parser(prog="devbox", usage="devbox [-h] [--json] COMMAND ...", parents=[common],
                    formatter_class=argparse.RawDescriptionHelpFormatter)
    # The commands are listed in groups in the description instead of argparse's flat list.
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND", help=argparse.SUPPRESS,
                                prog="devbox")
    helps: dict[str, str] = {}
    nested: list[tuple[argparse.ArgumentParser, str, dict[str, str]]] = []

    def add(name, func, help, **kw):
        p = group(name, help, **kw)
        p.set_defaults(func=func)
        return p

    def group(name, help, **kw):
        helps[name] = help
        kw.setdefault("description", describe(help))
        return sub.add_parser(name, help=help, parents=[common], **kw)

    def subcommands(name, help, dest):
        """A command with subcommands (`devbox db dump`), listed like the top-level commands."""
        p = group(name, help, usage=f"devbox {name} [-h] [--json] COMMAND ...",
                  formatter_class=argparse.RawDescriptionHelpFormatter)
        children: dict[str, str] = {}
        nested.append((p, help, children))
        subs = p.add_subparsers(dest=dest, required=True, metavar="COMMAND", help=argparse.SUPPRESS,
                                prog=f"devbox {name}")
        subs.children = children
        return subs

    def add_sub(subs, name, func, help, **kw):
        subs.children[name] = help
        kw.setdefault("description", describe(help))
        p = subs.add_parser(name, help=help, parents=[common], **kw)
        p.set_defaults(func=func)
        return p

    def project_arg(p, optional=False):
        if optional:
            p.add_argument("name", nargs="?", help="project name (default: all projects)")
        else:
            p.add_argument("name", help="project name")

    proj_sub = subcommands("project", "register projects and keep notes on how to run them", "project_command")

    p = add_sub(proj_sub, "add", cmd_project_add, "register a project")
    project_arg(p)
    p.add_argument("--path", required=True, help="local project folder")

    add_sub(proj_sub, "list", cmd_project_list, "list projects")

    p = add_sub(proj_sub, "notes", cmd_project_notes, "show or replace a project's notes")
    project_arg(p)
    notes = p.add_mutually_exclusive_group()
    notes.add_argument("--set", metavar="TEXT", help="replace the notes with TEXT")
    notes.add_argument("--set-file", metavar="FILE", help="replace the notes with FILE ('-' for stdin)")

    p = add_sub(proj_sub, "set", cmd_project_set, "change project settings")
    project_arg(p)
    p.add_argument("--idle-timeout", metavar="DURATION",
                   help="e.g. 2h, 1d, off, hour-end (stop before the next billing hour), or 'default'")
    p.add_argument("--startup-timeout", metavar="DURATION", help="deadline for `up`, e.g. 10m, or 'default'")

    p = add_sub(proj_sub, "remove", cmd_project_remove, "hide a project (cost history is kept)")
    project_arg(p)

    p = add("server-types", cmd_server_types, "list server types that can be ordered, cheapest first")
    p.add_argument("--min-cores", type=int, metavar="N", help="at least N vCPUs")
    p.add_argument("--min-memory", type=float, metavar="GB", help="at least this much memory")
    p.add_argument("--arch", choices=["x86", "arm"], help="CPU architecture")
    p.add_argument("--location", help="e.g. fsn1, nbg1, hel1, ash, hil, sin")
    p.add_argument("--zone", help="network zone, e.g. eu-central, us-east, us-west, ap-southeast")
    p.add_argument("--all", action="store_true", help="include types that are currently unavailable")

    for name, help, require_snapshot in [
        ("up", "create (restoring the latest snapshot, if any) or reuse the server, and sync code", False),
        ("resume", "like up, but only from a snapshot", True),
    ]:
        p = add(name, cmd_up, help, epilog=f"Defaults such as max_servers, server_type and startup_timeout are set in "
                                            f"{config.config_dir() / 'config.toml'}.")
        project_arg(p)
        p.add_argument("--type", help="server type for a new server (default: last used)")
        p.add_argument("--location", help="location for a new server (default: last used)")
        p.add_argument("--host", metavar="HOST",
                       help="run the project in a container on this own host (see `devbox host add`)")
        p.add_argument("--cpus", type=int, metavar="N", help="CPU limit of a new or existing workspace (with --host)")
        p.add_argument("--memory", metavar="SIZE", help="memory limit of a workspace, e.g. 4GiB (with --host)")
        p.add_argument("--isolate", action=argparse.BooleanOptionalAction, default=None,
                       help="block traffic to other isolated workspaces on the host's bridge (with --host; "
                            "default: incus_isolate in config, off)")
        p.add_argument("--additional", "--force", dest="additional", action="store_true",
                       help="create a server even if max_servers are already running (this run only)")
        p.add_argument("--over-budget", action="store_true", help="create even if the monthly budget is used up")
        p.add_argument("--startup-timeout", metavar="DURATION", help="deadline for the whole startup, e.g. 5m (default from config/project)")
        p.add_argument("--cleanup-on-failure", action="store_true",
                       help="if startup fails, delete the server, but only a fresh one created by this run")
        p.set_defaults(require_snapshot=require_snapshot, fresh=False)
        if not require_snapshot:
            p.add_argument("--fresh", action="store_true", help="ignore snapshots and start from a clean image")

    host_sub = subcommands("host", "own machines that run projects as Incus containers", "host_command")
    p = add_sub(host_sub, "add", cmd_host_add, "register a machine reachable over SSH and pin its host key")
    p.add_argument("name", help="host name")
    p.add_argument("--ssh", required=True, metavar="USER@HOST", help="SSH target (a name from your ssh config works)")
    p.add_argument("--key", metavar="PATH", help="identity file for the host (default: your ssh config and agent)")
    p.add_argument("--fingerprint", metavar="SHA256:...", help="pin the host key only if it has this fingerprint")
    p.add_argument("--yes", action="store_true", help="pin the host key shown without asking")
    add_sub(host_sub, "list", cmd_host_list, "list hosts and the workspaces on them")
    p = add_sub(host_sub, "bootstrap", cmd_host_bootstrap, "show, then with --yes apply, what a host needs to run workspaces")
    p.add_argument("name", help="host name")
    p.add_argument("--yes", action="store_true", help="apply the plan (install and initialise Incus, firewall rules)")
    p.add_argument("--zabbly", action="store_true",
                   help="plan Incus from the Zabbly repository (install, or upgrade an old archive version); "
                        "applied only together with --yes")
    p = add_sub(host_sub, "remove", cmd_host_remove, "forget a host (the machine is never touched)")
    p.add_argument("name", help="host name")
    p.add_argument("--force", action="store_true", help="delete the workspaces on the host first")
    p.add_argument("--dump", action="store_true", help="with --force: dump the registered databases of the workspaces first")
    p.add_argument("--no-dump", action="store_true",
                   help="with --force: delete even though a registered database has no recent dump (its data is lost)")

    p = add("status", cmd_status, "show servers, processes, capacity headroom, preview URLs and cost so far")
    project_arg(p, optional=True)

    p = add("pause", cmd_down, "snapshot the server, then delete it; `up` restores it (own hosts: stop the container)")
    project_arg(p)
    p.add_argument("--dump", action="store_true", help="also dump all project databases locally first")
    p.add_argument("--at-hour-end", action="store_true",
                   help="keep the server until just before its next billing hour, then pause it (needs autostop)")
    p.set_defaults(snapshot=True)

    p = add("down", cmd_down, "delete the server (own hosts: the container)")
    project_arg(p)
    p.add_argument("--snapshot", action="store_true", help="snapshot the server first (same as pause)")
    p.add_argument("--dump", action="store_true", help="dump all project databases locally first")
    p.add_argument("--no-dump", action="store_true",
                   help="delete even though a registered database has no recent dump (its data is lost)")
    p.add_argument("--at-hour-end", action="store_true",
                   help="keep the server until just before its next billing hour, then delete it (needs autostop)")

    p = add("touch", cmd_touch, "record activity so idle shutdown waits, or hold the server (--for 2h)")
    project_arg(p)
    p.add_argument("--for", dest="hold", metavar="DURATION",
                   help="hold: idle shutdown waits until this much time has passed (max 24h), e.g. while testing the preview")
    p.add_argument("--clear", action="store_true", help="end a hold early")

    p = add("sync", cmd_sync, "copy local code to the server")
    project_arg(p)
    p.add_argument("--watch", action="store_true", help="keep running and sync whenever local files change")
    p.add_argument("--interval", type=float, default=1.0, metavar="SECONDS", help="how often --watch checks (default 1)")

    p = add("pull", cmd_pull, "copy files that differ on the server into a local staging folder for review")
    project_arg(p)
    p.add_argument("paths", nargs="*", help="only these files or folders (Git-ignored ones included)")
    p.add_argument("--all", action="store_true", help="include files Git ignores (dependencies are still skipped)")

    p = add(
        "exec", cmd_exec, "run a command on the server",
        description="Run a command in /srv/app. A single argument is run as a shell script; "
        "several arguments are quoted as one command.",
        epilog="usage: devbox exec NAME [--detach --name PROC] -- CMD...",
    )
    project_arg(p)
    p.add_argument("--detach", action="store_true", help="run in the background as a named process")
    p.add_argument("--name", dest="proc", metavar="PROC", help="process name for --detach")
    p.add_argument(
        "--keep-alive", action="store_true",
        help="with --detach: idle shutdown waits while this process runs (for long builds, not dev servers)",
    )
    p.add_argument(
        "--timeout", type=float, metavar="SECONDS",
        help="stop the command on the server after this many seconds (foreground only; exit code 124)",
    )

    p = add("ps", cmd_ps, "list background processes")
    project_arg(p)

    p = add("logs", cmd_logs, "show output from a background process")
    project_arg(p)
    p.add_argument("proc", help="background process name (see `devbox ps`)")
    p.add_argument("-f", "--follow", action="store_true", help="keep printing new output until Ctrl-C")
    p.add_argument("-n", "--lines", type=int, default=200, help="how many recent lines to show (default 200)")

    p = add("stop", cmd_stop, "stop a background process")
    project_arg(p)
    p.add_argument("proc", help="background process name (see `devbox ps`)")

    p = add("forward", cmd_forward, "forward local ports to ports on the server until Ctrl-C")
    project_arg(p)
    p.add_argument("ports", nargs="+", metavar="PORT", help="REMOTE or LOCAL:REMOTE, e.g. 5432 or 15432:5432")

    p = add("ssh", cmd_ssh, "open a shell on the server")
    project_arg(p)

    p = add("expose", cmd_expose, "open a public preview URL to a port on the server (also in $DEVBOX_PREVIEW_URL)")
    project_arg(p)
    p.add_argument("port", type=int, help="port the app listens on, on the server")
    p.add_argument("--name", dest="preview", metavar="PREVIEW",
                   help="name of this preview, for several side by side (default: 'default')")
    p.add_argument("--wait-for", metavar="PATH", help="only open the preview once PATH answers 2xx/3xx")
    p.add_argument("--wait-timeout", metavar="DURATION", default=DEFAULT_WAIT_TIMEOUT,
                   help=f"how long --wait-for waits (default {DEFAULT_WAIT_TIMEOUT})")
    p.add_argument("--protect", action="store_true", help="require a password (HTTP basic auth)")
    p.add_argument("--quick", action="store_true",
                   help="random trycloudflare.com URL even when preview_domain is set")

    p = add("unexpose", cmd_unexpose, "close previews (all, or the ones named)")
    project_arg(p)
    p.add_argument("preview", nargs="*", help="preview names (default: all of the project's previews)")

    sec_sub = subcommands("secrets", "env values stored locally and written to the server", "secrets_command")
    p = add_sub(sec_sub, "set", cmd_secrets_set, "store KEY=VALUE pairs (written to the server now and on every up)")
    project_arg(p)
    p.add_argument("assignments", nargs="*", metavar="KEY=VALUE", help="values to store")
    p.add_argument("--file", default=envsecrets.DEFAULT_FILE, help="env file in the project (default .env)")
    p.add_argument("--from-file", metavar="PATH", help="read KEY=VALUE lines from a .env file ('-' for stdin)")
    p.add_argument("--no-push", action="store_true", help="only store; don't write to a running server")
    p = add_sub(sec_sub, "list", cmd_secrets_list, "show stored key names (never values)")
    project_arg(p)
    p = add_sub(sec_sub, "unset", cmd_secrets_unset, "forget stored keys")
    project_arg(p)
    p.add_argument("keys", nargs="+", metavar="KEY", help="key names to forget")
    p.add_argument("--file", default=envsecrets.DEFAULT_FILE, help="env file in the project (default .env)")
    p = add_sub(sec_sub, "push", cmd_secrets_push, "write stored secrets to the running server")
    project_arg(p)

    db_sub = subcommands("db", "describe project databases, dump and restore them", "db_command")
    add_sub(db_sub, "engines", cmd_db_engines, "supported engines and their options")
    p = add_sub(db_sub, "add", cmd_db_add, "describe a project database")
    project_arg(p)
    p.add_argument("database", help="a short name for this database, e.g. main")
    p.add_argument("--engine", required=True, choices=sorted(databases.ENGINES), help="database engine")
    p.add_argument("--option", action="append", metavar="KEY=VALUE", help="engine option (see `devbox db engines`)")
    p = add_sub(db_sub, "list", cmd_db_list, "project databases and their latest dumps")
    project_arg(p)
    p = add_sub(db_sub, "remove", cmd_db_remove, "forget a database (dump files are kept)")
    project_arg(p)
    p.add_argument("database", help="database name (see `devbox db list`)")
    p = add_sub(db_sub, "dump", cmd_db_dump, "dump a database from the server to a local file")
    project_arg(p)
    p.add_argument("database", nargs="?", help="database name (default: the project's only database)")
    p.add_argument("--output", "-o", metavar="FILE", help="default: ~/.local/state/devbox/dumps/NAME/")
    p = add_sub(db_sub, "restore", cmd_db_restore, "replace a database on the server with a dump")
    project_arg(p)
    p.add_argument("database", nargs="?", help="database name (default: the project's only database)")
    p.add_argument("--file", metavar="FILE", help="default: the latest dump of this database")
    p.add_argument("--yes", action="store_true", help="confirm replacing the data")

    snap_sub = subcommands("snapshot", "list and delete snapshots", "snapshot_command")
    p = add_sub(snap_sub, "list", cmd_snapshot_list, "list snapshots and their cost")
    project_arg(p, optional=True)
    p = add_sub(snap_sub, "delete", cmd_snapshot_delete, "delete a snapshot")
    p.add_argument("image_id", type=int, help="snapshot image ID (see `devbox snapshot list`)")

    p = add("costs", cmd_costs, "estimated server, IPv4 and snapshot costs for a period, grouped")
    p.add_argument("--project", help="only this project")
    period = p.add_mutually_exclusive_group()
    period.add_argument("--month", metavar="YYYY-MM", help="one calendar month (UTC)")
    period.add_argument("--days", metavar="N", help="the last N days (1 or more)")
    period.add_argument("--since", metavar="YYYY-MM-DD", help="from this day (UTC)")
    p.add_argument("--until", metavar="YYYY-MM-DD", help="up to, not including, this day")
    p.add_argument("--by", choices=costs.GROUPINGS, default="project", help="grouping (default: project)")

    p = add("history", cmd_history, "past servers and snapshots with dates, cost and activity")
    project_arg(p, optional=True)
    p.add_argument("--limit", type=int, metavar="N", help="only the N most recent servers and snapshots")

    p = add("idle-check", cmd_idle_check, "pause or delete servers idle past their timeout (run from cron)")
    p.add_argument("--dry-run", action="store_true", help="only report what would happen")

    auto_sub = subcommands("autostop", "schedule idle-check with cron and check that it runs", "autostop_command")
    p = add_sub(auto_sub, "enable", cmd_autostop_enable, "show, then with --yes test and install, the cron entry")
    p.add_argument("--yes", action="store_true", help="test-run the scheduled command and install it")
    add_sub(auto_sub, "status", cmd_autostop_status, "schedule health, coverage and when servers will be checked")
    p = add_sub(auto_sub, "disable", cmd_autostop_disable, "show, then with --yes remove, this config's cron entry")
    p.add_argument("--yes", action="store_true", help="really remove the cron entry")

    add("doctor", cmd_doctor, "check config, tools, Hetzner access, SSH key, firewall, leftovers and scheduling")

    p = add("cleanup", cmd_cleanup, "list unused devbox resources and stale local files; delete them with --yes")
    p.add_argument("--yes", action="store_true", help="really delete the listed resources")
    p.add_argument("--controller", metavar="ID",
                   help="instead, clean up after another devbox install that is no longer used (including its snapshots)")

    parser.description = f"{DESCRIPTION}\n\n{command_list(helps)}"
    parser.epilog = config_epilog()
    for p, help, children in nested:
        p.description = "\n".join([describe(help), "", "commands:", *help_columns(list(children.items()))])
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Everything after the first `--` is the remote command for `exec`.
    cmd: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, cmd = argv[:i], argv[i + 1:]
    args = build_parser(json_errors="--json" in argv).parse_args(argv)
    args.json = getattr(args, "json", False)
    args.cmd = cmd
    ctx = Context(args)
    try:
        return args.func(ctx)
    except DevboxError as e:
        if args.json:
            print(json.dumps({"error": str(e), **({"code": e.code} if e.code else {}), **e.details}, default=str))
        else:
            print(f"error: {e}", file=sys.stderr)
        return e.exit_code
    except KeyboardInterrupt:
        return 130
