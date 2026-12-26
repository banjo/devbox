"""Leftovers of other controllers (`cleanup --controller`) and `snapshot_max_age`."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from devbox import DevboxError, config, db
from test_cli import cloud, isolated, run  # noqa: F401
from test_hetzner import IMAGE, fake_hcloud  # noqa: F401

OTHER = {"managed-by": "devbox", "devbox-controller": "old"}


def left(kind, id, controller="old", in_use=False, **extra):
    return {"kind": kind, "id": id, "name": f"{kind}-{id}", "controller": controller, "in_use": in_use, **extra}


def leftovers():
    return [
        left("snapshot", 1, project="crm", created="2026-10-31T10:00:00Z", size_gb=2.9),
        left("firewall", 2), left("firewall", 3, in_use=True), left("ssh-key", 4, public_key="ssh-ed25519 OLD x"),
        left("firewall", 5, controller="laptop"),
    ]


def write_config(isolated, text):  # noqa: F811
    path = isolated / "config" / "devbox" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_cleanup_mentions_other_controllers_but_never_deletes_them(capsys, isolated, cloud):  # noqa: F811
    cloud.foreign_leftovers = leftovers()
    code, out, _ = run(capsys, "cleanup", "--yes")
    assert code == 0 and "nothing to clean up" in out
    assert "devbox cleanup --controller old" in out and "1 snapshot, 2 firewalls, 1 ssh-key" in out
    assert len(cloud.foreign_leftovers) == 5


def test_doctor_mentions_other_controllers(capsys, isolated, cloud, monkeypatch):  # noqa: F811
    monkeypatch.setattr("devbox.cli.resolve_ssh_allow", lambda cidrs: ["192.0.2.1/32"])
    monkeypatch.setattr("devbox.providers.hetzner.shutil.which", lambda name: name)
    cloud.foreign_leftovers = leftovers()
    checks = json.loads(run(capsys, "doctor", "--json")[1])["checks"]
    assert len([c for c in checks if c["check"] == "other controllers"]) == 2


def test_cleanup_controller_lists_then_deletes_only_that_controller(capsys, isolated, cloud):  # noqa: F811
    cloud.foreign_leftovers = leftovers()
    code, out, _ = run(capsys, "cleanup", "--controller", "old")
    assert code == 0 and "project crm, from 2026-10-31, 2.9 GB" in out
    assert "devbox cleanup --controller old --yes" in out and len(cloud.foreign_leftovers) == 5
    code, out, _ = run(capsys, "cleanup", "--controller", "old", "--yes")
    assert code == 0 and "firewall-3 (3) is still attached" in out
    assert [r["id"] for r in cloud.foreign_leftovers] == [3, 5]


def test_cleanup_controller_refuses_own_id_and_controllers_with_servers(capsys, isolated, cloud):  # noqa: F811
    write_config(isolated, 'controller_id = "test"\n')
    cloud.foreign_leftovers = leftovers()
    cloud.foreign = [{"id": 9, "name": "devbox-x", "status": "running", "ip": None, "server_type": "cx23",
                      "location": "fsn1", "project": "x", "created": None, "controller": "old"}]
    code, _, err = run(capsys, "cleanup", "--controller", "test", "--yes")
    assert code == 1 and "is this devbox install" in err
    code, _, err = run(capsys, "cleanup", "--controller", "old", "--yes")
    assert code == 1 and "still has server(s): devbox-x" in err
    assert "--controller old" not in run(capsys, "cleanup")[1]
    assert len(cloud.foreign_leftovers) == 5


def test_cleanup_controller_keeps_the_key_this_install_uses(capsys, isolated, cloud):  # noqa: F811
    key = isolated / "key"
    (isolated / "key.pub").write_text("ssh-ed25519 OLD me")
    write_config(isolated, f'ssh_key = "{key}"\n')
    cloud.foreign_leftovers = leftovers()
    _, out, _ = run(capsys, "cleanup", "--controller", "old", "--yes")
    assert "is the key this install uses" in out
    assert 4 in [r["id"] for r in cloud.foreign_leftovers]


def test_hetzner_foreign_resources_and_ownership(fake_hcloud):  # noqa: F811
    hc, calls, respond = fake_hcloud
    foreign = dict(IMAGE, id=901, labels={**OTHER, "project": "x"})
    respond("server_list", [])
    respond("image_list", [IMAGE, foreign])
    respond("firewall_list", [{"id": 1, "name": "a", "labels": OTHER, "applied_to": []},
                              {"id": 2, "name": "prod", "labels": {}, "applied_to": []},
                              {"id": 3, "name": "legacy", "labels": {"managed-by": "devbox"}, "applied_to": []}])
    respond("ssh-key_list", [{"id": 4, "name": "k", "labels": OTHER, "public_key": "ssh-ed25519 A"}])
    assert [(r["kind"], r["id"], r["controller"]) for r in hc.foreign_resources()] == [
        ("snapshot", 901, "old"), ("firewall", 1, "old"), ("ssh-key", 4, "old")]
    respond("image_describe", foreign)
    with pytest.raises(DevboxError, match="refusing"):
        hc.delete_image(901)
    hc.as_controller("old").delete_image(901)
    assert calls()[-1]["args"] == ["image", "delete", "901"]
    assert hc.controller_id == "abc123"


# snapshot_max_age


def paused(capsys, isolated, cloud, days):  # noqa: F811
    run(capsys, "project", "add", "crm", "--path", str(isolated / "crm"))
    assert run(capsys, "up", "crm", "--type", "cx23", "--location", "fsn1")[0] == 0
    assert run(capsys, "pause", "crm")[0] == 0
    return age(days)


def age(days):
    conn = db.connect(config.load().db_path)
    conn.execute("UPDATE snapshots SET created_at = ?", ((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(),))
    return conn


def test_old_snapshots_stay_by_default(capsys, isolated, cloud):  # noqa: F811
    paused(capsys, isolated, cloud, 400)
    run(capsys, "idle-check")
    assert len(cloud.images) == 1


def test_expired_snapshot_is_deleted_by_idle_check(capsys, isolated, cloud):  # noqa: F811
    conn = paused(capsys, isolated, cloud, 31)
    write_config(isolated, 'snapshot_max_age = "30d"\n')
    assert "deleted automatically after" in run(capsys, "status")[1]
    assert "deleted automatically after" in run(capsys, "snapshot", "list")[1]
    code, out, _ = run(capsys, "idle-check", "--dry-run")
    assert code == 0 and "would delete it" in out and len(cloud.images) == 1
    code, out, _ = run(capsys, "idle-check")
    assert code == 0 and "older than 30d, deleted" in out
    assert cloud.images == {} and db.snapshots(conn, "crm") == []


def test_newer_snapshot_is_kept(capsys, isolated, cloud):  # noqa: F811
    paused(capsys, isolated, cloud, 29)
    write_config(isolated, 'snapshot_max_age = "30d"\n')
    run(capsys, "idle-check")
    assert len(cloud.images) == 1


def test_expired_snapshot_is_kept_while_the_project_has_a_server(capsys, isolated, cloud):  # noqa: F811
    paused(capsys, isolated, cloud, 31)
    run(capsys, "up", "crm")
    write_config(isolated, 'snapshot_max_age = "30d"\n')
    run(capsys, "idle-check")
    assert len(cloud.images) == 1


def test_expired_snapshot_with_an_undumped_database_is_kept(capsys, isolated, cloud):  # noqa: F811
    paused(capsys, isolated, cloud, 31)
    assert run(capsys, "db", "add", "crm", "main", "--engine", "sqlite", "--option", "path=app.db")[0] == 0
    write_config(isolated, 'snapshot_max_age = "30d"\n')
    run(capsys, "idle-check")
    assert len(cloud.images) == 1
    assert "has no dump" in run(capsys, "status")[1]


def test_expired_snapshot_with_a_dump_from_before_the_pause_is_deleted(capsys, isolated, cloud, monkeypatch):  # noqa: F811
    conn = paused(capsys, isolated, cloud, 31)
    run(capsys, "db", "add", "crm", "main", "--engine", "sqlite", "--option", "path=app.db")
    write_config(isolated, 'snapshot_max_age = "30d"\n')
    dump = isolated / "main.dump"
    dump.write_text("x")
    monkeypatch.setattr("devbox.cli.list_dumps", lambda ctx, project, database: [{"path": str(dump)}])
    # The server was used before the dump and paused after it.
    conn.execute("UPDATE servers SET created_at = '2026-01-01T00:00:00+00:00'")
    conn.execute("UPDATE events SET at = '2026-01-01T00:00:00+00:00' WHERE kind != 'pause'")
    conn.execute("UPDATE events SET at = '2099-01-01T00:00:00+00:00' WHERE kind = 'pause'")
    run(capsys, "idle-check")
    assert cloud.images == {}


def test_failed_expiry_is_reported_and_retried(capsys, isolated, cloud, monkeypatch):  # noqa: F811
    paused(capsys, isolated, cloud, 31)
    write_config(isolated, 'snapshot_max_age = "30d"\n')

    def locked(image_id):
        raise DevboxError("locked")

    with monkeypatch.context() as m:
        m.setattr(cloud, "delete_image", locked)
        code, out, _ = run(capsys, "idle-check")
        assert code == 1 and "delete FAILED: locked" in out
    assert run(capsys, "idle-check")[0] == 0 and cloud.images == {}


@pytest.mark.parametrize("value", ["5m", "0d", "soon"])
def test_invalid_max_age(isolated, value):  # noqa: F811
    write_config(isolated, f'snapshot_max_age = "{value}"\n')
    with pytest.raises(DevboxError, match="snapshot_max_age"):
        config.load()
