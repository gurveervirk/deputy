import json
import os
import shutil
import sqlite3
import time

import pytest
from typer.testing import CliRunner

from deputy import app
from deputy.database.sqlite import (
    add_missing_planner_statistics,
    get_branch_files,
    get_dependency,
    init_schema,
    open_database,
    refresh_planner_statistics,
    set_metadata,
)
from deputy.tools.core import run_sync


def _install_package(site_packages, dist_name, package, modules):
    package_dir = site_packages / package
    package_dir.mkdir(parents=True)
    (package_dir / "__init__.py").write_text("")
    for module, source in modules.items():
        (package_dir / f"{module}.py").write_text(source)
    dist_info = site_packages / f"{dist_name}-1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: 1.0\n"
    )
    (dist_info / "top_level.txt").write_text(f"{package}\n")


def _sync_with_dependencies(tmp_path, monkeypatch, project, venv):
    db_path = tmp_path / "deputy.db"
    conn = open_database(str(db_path))
    init_schema(conn)
    set_metadata(conn, "base_path", str(project))
    conn.commit()
    conn.close()
    (project / ".deputyconfig").write_text(f"venv_path={venv}\n")
    monkeypatch.chdir(project)
    monkeypatch.setattr(
        "deputy.tools.core._open_database", lambda: open_database(str(db_path))
    )
    monkeypatch.setattr("deputy.tools.core.get_current_branch", lambda: "main")
    run_sync(force=True, sync_deps=True)
    return open_database(str(db_path))


def test_dependency_sync_indexes_installed_package_entities(tmp_path, monkeypatch):
    project, venv, site_packages = _make_project(tmp_path)
    cache = site_packages / "acme_billing" / "__pycache__"
    cache.mkdir()
    (cache / "stale.py").write_text("class Stale:\n    pass\n")

    conn = _sync_with_dependencies(tmp_path, monkeypatch, project, venv)

    rows = conn.execute(
        "SELECT full_path, type, metadata_json FROM entities "
        "WHERE full_path LIKE 'acme_billing%'"
    ).fetchall()
    by_path = {row["full_path"]: row for row in rows}
    assert "acme_billing.invoice.Invoice" in by_path
    metadata = json.loads(by_path["acme_billing.invoice.Invoice"]["metadata_json"])
    assert metadata["package_name"] == "acme-billing"
    assert metadata["source"] == "dependency"
    assert not os.path.isabs(metadata.get("path", "relative"))
    assert not any("stale" in path.lower() for path in by_path)
    project_paths = {
        row["full_path"] for row in conn.execute("SELECT full_path FROM entities")
    }
    assert "app.App" in project_paths


def test_dependency_sync_indexes_a_module_in_a_declared_encoding(tmp_path, monkeypatch):
    project, venv, site_packages = _make_project(tmp_path)
    _install_package(site_packages, "acme-legacy", "acme_legacy", {})
    (site_packages / "acme_legacy" / "rates.py").write_bytes(
        b'# -*- coding: latin-1 -*-\nclass Tariff:\n    """Rate in \xe9cus."""\n'
    )

    conn = _sync_with_dependencies(tmp_path, monkeypatch, project, venv)
    conn.close()
    conn = _resync(tmp_path)

    paths = {row["full_path"] for row in conn.execute("SELECT full_path FROM entities")}
    assert "acme_legacy.rates.Tariff" in paths
    assert "acme_billing.invoice.Invoice" in paths
    assert "app.App" in paths


def _make_project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text("class App:\n    pass\n")
    venv = project / ".venv"
    site_packages = venv / "lib" / "python3.12" / "site-packages"
    site_packages.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    _install_package(
        site_packages,
        "acme-billing",
        "acme_billing",
        {"invoice": "class Invoice:\n    pass\n"},
    )
    return project, venv, site_packages


def _install_shipping(site_packages):
    _install_package(
        site_packages,
        "acme-shipping",
        "acme_shipping",
        {"parcel": "class Parcel:\n    pass\n"},
    )


def _add_extra_class(project):
    (project / "app.py").write_text(
        "class App:\n    pass\n\n\nclass Extra:\n    pass\n"
    )


def _resync(tmp_path, sync_deps=True):
    run_sync(force=False, sync_deps=sync_deps)
    return open_database(str(tmp_path / "deputy.db"))


def _dependency_paths(conn, branch=None):
    if branch is None:
        rows = conn.execute(
            "SELECT full_path FROM entities "
            "WHERE json_extract(metadata_json, '$.source') = 'dependency'"
        )
    else:
        rows = conn.execute(
            "SELECT e.full_path FROM entities e "
            "JOIN branch_entities be ON be.entity_id = e.id "
            "WHERE be.branch_name = ? "
            "AND json_extract(e.metadata_json, '$.source') = 'dependency'",
            (branch,),
        )
    return {row["full_path"] for row in rows}


def _dependency_names(conn):
    return {row["package_name"] for row in conn.execute("SELECT * FROM dependencies")}


def _dependency_version(conn, package_name):
    row = conn.execute(
        "SELECT version FROM dependencies WHERE package_name = ?", (package_name,)
    ).fetchone()
    return row["version"] if row else None


def _dangling_mappings(conn):
    return conn.execute(
        "SELECT COUNT(*) FROM branch_entities "
        "WHERE entity_id NOT IN (SELECT id FROM entities)"
    ).fetchone()[0]


def _upgrade_billing(site_packages):
    shutil.rmtree(site_packages / "acme-billing-1.0.dist-info")
    dist_info = site_packages / "acme-billing-2.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: acme-billing\nVersion: 2.0\n"
    )
    (dist_info / "top_level.txt").write_text("acme_billing\n")
    (site_packages / "acme_billing" / "invoice.py").write_text(
        "class Bill:\n    pass\n"
    )


def test_dependency_installed_without_project_change_is_indexed(tmp_path, monkeypatch):
    project, venv, site_packages = _make_project(tmp_path)
    _sync_with_dependencies(tmp_path, monkeypatch, project, venv).close()

    _install_shipping(site_packages)
    conn = _resync(tmp_path)

    assert "acme_shipping.parcel.Parcel" in _dependency_paths(conn)
    assert "acme_shipping.parcel.Parcel" in _dependency_paths(conn, "main")
    assert "acme-shipping" in _dependency_names(conn)
    assert "acme_billing.invoice.Invoice" in _dependency_paths(conn, "main")


def test_dependency_removed_without_project_change_is_cleaned(tmp_path, monkeypatch):
    project, venv, site_packages = _make_project(tmp_path)
    _sync_with_dependencies(tmp_path, monkeypatch, project, venv).close()

    shutil.rmtree(site_packages / "acme_billing")
    shutil.rmtree(site_packages / "acme-billing-1.0.dist-info")
    conn = _resync(tmp_path)

    assert _dependency_paths(conn) == set()
    assert "acme-billing" not in _dependency_names(conn)
    assert _dangling_mappings(conn) == 0


def test_dependency_installed_with_mtime_only_project_change_is_mapped(
    tmp_path, monkeypatch
):
    project, venv, site_packages = _make_project(tmp_path)
    _sync_with_dependencies(tmp_path, monkeypatch, project, venv).close()

    _install_shipping(site_packages)
    source = project / "app.py"
    stat = source.stat()
    os.utime(source, (stat.st_atime, stat.st_mtime + 100))
    conn = _resync(tmp_path)

    assert "acme_shipping.parcel.Parcel" in _dependency_paths(conn, "main")


def test_dependency_upgraded_without_project_change_replaces_entities(
    tmp_path, monkeypatch
):
    project, venv, site_packages = _make_project(tmp_path)
    _sync_with_dependencies(tmp_path, monkeypatch, project, venv).close()

    _upgrade_billing(site_packages)
    conn = _resync(tmp_path)

    assert "acme_billing.invoice.Bill" in _dependency_paths(conn, "main")
    assert "acme_billing.invoice.Invoice" not in _dependency_paths(conn)
    assert _dependency_version(conn, "acme-billing") == "2.0"
    assert _dangling_mappings(conn) == 0


def test_dependency_upgraded_with_mtime_only_project_change_replaces_entities(
    tmp_path, monkeypatch
):
    project, venv, site_packages = _make_project(tmp_path)
    _sync_with_dependencies(tmp_path, monkeypatch, project, venv).close()

    _upgrade_billing(site_packages)
    source = project / "app.py"
    stat = source.stat()
    os.utime(source, (stat.st_atime, stat.st_mtime + 100))
    conn = _resync(tmp_path)

    assert "acme_billing.invoice.Bill" in _dependency_paths(conn, "main")
    assert "acme_billing.invoice.Invoice" not in _dependency_paths(conn)
    assert _dependency_version(conn, "acme-billing") == "2.0"
    assert _dangling_mappings(conn) == 0


def test_unchanged_dependency_is_not_reprocessed(tmp_path, monkeypatch):
    import deputy.tools.core as core

    project, venv, _ = _make_project(tmp_path)
    _sync_with_dependencies(tmp_path, monkeypatch, project, venv).close()

    processed = []
    original = core.process_dependency

    def recording(name, *args, **kwargs):
        processed.append(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(core, "process_dependency", recording)

    conn = _resync(tmp_path)
    assert processed == []
    assert "acme_billing.invoice.Invoice" in _dependency_paths(conn, "main")

    _add_extra_class(project)
    conn = _resync(tmp_path)
    assert processed == []
    assert "acme_billing.invoice.Invoice" in _dependency_paths(conn, "main")
    assert "app.Extra" in {
        row["full_path"] for row in conn.execute("SELECT full_path FROM entities")
    }


def test_dependency_entities_return_after_sync_deps_is_toggled(tmp_path, monkeypatch):
    project, venv, _ = _make_project(tmp_path)
    _sync_with_dependencies(tmp_path, monkeypatch, project, venv).close()

    _add_extra_class(project)
    conn = _resync(tmp_path, sync_deps=False)
    assert _dependency_paths(conn, "main") == set()
    conn.close()

    conn = _resync(tmp_path, sync_deps=True)
    assert "acme_billing.invoice.Invoice" in _dependency_paths(conn, "main")


def test_dependency_entities_are_mapped_to_a_new_branch(tmp_path, monkeypatch):
    project, venv, _ = _make_project(tmp_path)
    _sync_with_dependencies(tmp_path, monkeypatch, project, venv).close()

    monkeypatch.setattr("deputy.tools.core.get_current_branch", lambda: "feature")
    _add_extra_class(project)
    conn = _resync(tmp_path)

    assert "acme_billing.invoice.Invoice" in _dependency_paths(conn, "feature")
    assert "acme_billing.invoice.Invoice" in _dependency_paths(conn, "main")


PARCEL = "acme_shipping.parcel.Parcel"
INVOICE = "acme_billing.invoice.Invoice"


def _cli(*args):
    return CliRunner().invoke(app, list(args))


def _init_cli_project(tmp_path, monkeypatch):
    project, venv, site_packages = _make_project(tmp_path)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.chdir(project)
    assert _cli("init").exit_code == 0
    (project / ".deputyconfig").write_text(f"venv_path={venv}\n")
    assert _cli("sync", "--sync-deps").exit_code == 0
    return project, site_packages


def _cli_finds(fqn):
    result = _cli("search", "--exact", fqn)
    assert result.exit_code == 0
    return "No matching entities found" not in result.output


def test_cli_finds_dependency_installed_without_project_change(tmp_path, monkeypatch):
    _project, site_packages = _init_cli_project(tmp_path, monkeypatch)
    assert _cli_finds(INVOICE)
    assert not _cli_finds(PARCEL)

    _install_shipping(site_packages)
    sync = _cli("sync", "--sync-deps")

    assert sync.exit_code == 0
    assert "Sync complete" in sync.output
    assert _cli_finds(PARCEL)
    info = _cli("info", PARCEL)
    assert info.exit_code == 0
    assert PARCEL in info.output
    assert "CLASS" in info.output
    assert _cli_finds(INVOICE)


def test_cli_stops_finding_dependency_removed_without_project_change(
    tmp_path, monkeypatch
):
    project, site_packages = _init_cli_project(tmp_path, monkeypatch)
    _install_shipping(site_packages)
    _add_extra_class(project)
    assert _cli("sync", "--sync-deps").exit_code == 0
    assert _cli_finds(PARCEL)

    shutil.rmtree(site_packages / "acme_shipping")
    shutil.rmtree(site_packages / "acme-shipping-1.0.dist-info")
    assert _cli("sync", "--sync-deps").exit_code == 0

    assert not _cli_finds(PARCEL)
    assert "Entity not found" in _cli("info", PARCEL).output
    assert _cli_finds(INVOICE)


def test_cli_finds_dependency_again_after_sync_deps_is_toggled(tmp_path, monkeypatch):
    project, _site_packages = _init_cli_project(tmp_path, monkeypatch)
    assert _cli_finds(INVOICE)

    _add_extra_class(project)
    assert _cli("sync", "--no-sync-deps").exit_code == 0
    assert not _cli_finds(INVOICE)

    assert _cli("sync", "--sync-deps").exit_code == 0
    assert _cli_finds(INVOICE)


def test_cli_dependency_sync_is_repeatable(tmp_path, monkeypatch):
    _project, site_packages = _init_cli_project(tmp_path, monkeypatch)
    _install_shipping(site_packages)
    assert _cli("sync", "--sync-deps").exit_code == 0
    first = _cli("search", "acme_")
    assert _cli("sync", "--sync-deps").exit_code == 0
    second = _cli("search", "acme_")

    assert first.exit_code == second.exit_code == 0
    assert first.output == second.output
    assert PARCEL in first.output


CARRIER_V1 = (
    "class Carrier:\n"
    "    def quote(self):\n"
    "        return 1\n\n"
    "    def track(self):\n"
    "        return 1\n"
)
CARRIER_V2 = (
    "class BaseCarrier:\n"
    "    def cancel(self):\n"
    "        return True\n\n\n"
    "class Carrier(BaseCarrier):\n"
    "    def quote(self):\n"
    "        return 2\n\n"
    "    def label(self):\n"
    "        return 2\n"
)
COURIER_V3 = "class Courier:\n    def quote(self):\n        return 3\n"
APP_CARRIER = (
    "from acme_shipping.rates import Carrier\n\n\n"
    "class AcmeCarrier(Carrier):\n"
    "    def ship(self):\n"
    "        return self.quote()\n"
)


def _make_carrier_project(tmp_path, monkeypatch):
    project, venv, site_packages = _make_project(tmp_path)
    _install_package(
        site_packages, "acme-shipping", "acme_shipping", {"rates": CARRIER_V1}
    )
    (project / "app.py").write_text(APP_CARRIER)
    _sync_with_dependencies(tmp_path, monkeypatch, project, venv).close()
    return project, venv, site_packages


def _replace_shipping(site_packages, version, rates_source):
    for dist_info in site_packages.glob("acme-shipping-*.dist-info"):
        shutil.rmtree(dist_info)
    dist_info = site_packages / f"acme-shipping-{version}.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: acme-shipping\nVersion: {version}\n"
    )
    (dist_info / "top_level.txt").write_text("acme_shipping\n")
    (site_packages / "acme_shipping" / "rates.py").write_text(rates_source)


def _inherited_members(conn, class_path="app.AcmeCarrier"):
    rows = conn.execute(
        "SELECT e.name FROM entities e "
        "JOIN branch_entities be ON be.entity_id = e.id "
        "WHERE be.branch_name = 'main' "
        "AND json_extract(e.metadata_json, '$.inherited') = 1 "
        "AND e.full_path LIKE ?",
        (f"{class_path}.%",),
    )
    return {row["name"] for row in rows}


def _class_bases(conn, class_path="app.AcmeCarrier"):
    rows = conn.execute(
        "SELECT cb.base_full_path, cb.is_resolved, "
        "cb.base_entity_id IS NOT NULL "
        "AND cb.base_entity_id NOT IN (SELECT id FROM entities) AS dangling "
        "FROM class_bases cb JOIN entities c ON c.id = cb.class_entity_id "
        "WHERE c.full_path = ?",
        (class_path,),
    )
    return [
        (row["base_full_path"], bool(row["is_resolved"]), bool(row["dangling"]))
        for row in rows
    ]


def test_dependency_upgrade_without_project_change_refreshes_inherited_members(
    tmp_path, monkeypatch
):
    _project, _venv, site_packages = _make_carrier_project(tmp_path, monkeypatch)
    conn = open_database(str(tmp_path / "deputy.db"))
    assert _inherited_members(conn) == {"quote", "track"}
    conn.close()

    _replace_shipping(site_packages, "2.0", CARRIER_V2)
    conn = _resync(tmp_path)

    assert _inherited_members(conn) == {"cancel", "label", "quote"}
    assert _class_bases(conn) == [("acme_shipping.rates.Carrier", True, False)]


def test_dependency_upgrade_removing_base_class_leaves_it_unresolved(
    tmp_path, monkeypatch
):
    _project, _venv, site_packages = _make_carrier_project(tmp_path, monkeypatch)

    _replace_shipping(site_packages, "3.0", COURIER_V3)
    conn = _resync(tmp_path)

    assert _inherited_members(conn) == set()
    assert [(resolved, dangling) for _, resolved, dangling in _class_bases(conn)] == [
        (False, False)
    ]


def test_dependency_removal_without_project_change_clears_inherited_members(
    tmp_path, monkeypatch
):
    _project, _venv, site_packages = _make_carrier_project(tmp_path, monkeypatch)

    shutil.rmtree(site_packages / "acme_shipping")
    for dist_info in site_packages.glob("acme-shipping-*.dist-info"):
        shutil.rmtree(dist_info)
    conn = _resync(tmp_path)

    assert _inherited_members(conn) == set()
    assert [(resolved, dangling) for _, resolved, dangling in _class_bases(conn)] == [
        (False, False)
    ]


def test_unchanged_dependencies_do_not_reparse_the_project(tmp_path, monkeypatch):
    import deputy.tools.core as core

    _project, _venv, site_packages = _make_carrier_project(tmp_path, monkeypatch)
    empty = site_packages / "acme-empty-1.0.dist-info"
    empty.mkdir()
    (empty / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: acme-empty\nVersion: 1.0\n"
    )
    (empty / "top_level.txt").write_text("acme_empty\n")
    _resync(tmp_path).close()

    parsed = []
    original = core._process_files

    def recording(*args, **kwargs):
        parsed.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(core, "_process_files", recording)
    conn = _resync(tmp_path)

    assert parsed == []
    assert _inherited_members(conn) == {"quote", "track"}


def test_cli_lists_new_inherited_members_after_dependency_upgrade(
    tmp_path, monkeypatch
):
    project, site_packages = _init_cli_project(tmp_path, monkeypatch)
    _install_package(
        site_packages, "acme-shipping", "acme_shipping", {"rates": CARRIER_V1}
    )
    (project / "app.py").write_text(APP_CARRIER)
    assert _cli("sync", "--sync-deps").exit_code == 0
    assert _cli_finds("app.AcmeCarrier.track")

    _replace_shipping(site_packages, "2.0", CARRIER_V2)
    assert _cli("sync", "--sync-deps").exit_code == 0

    assert _cli_finds("app.AcmeCarrier.label")
    assert _cli_finds("app.AcmeCarrier.cancel")
    assert not _cli_finds("app.AcmeCarrier.track")


BRANCH_PATH_LOOKUP = (
    "SELECT e.* FROM entities e "
    "JOIN branch_entities be ON e.id = be.entity_id "
    "WHERE be.branch_name = ? AND e.full_path = ?"
)


def _branch_path_lookup_plan(conn):
    return [
        row[3]
        for row in conn.execute(
            f"EXPLAIN QUERY PLAN {BRANCH_PATH_LOOKUP}", ("main", "app.AcmeCarrier")
        )
    ]


def _has_statistics(conn):
    return conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name = 'sqlite_stat1'"
    ).fetchone()[0] == 1 and bool(
        conn.execute(
            "SELECT 1 FROM sqlite_stat1 WHERE idx = 'idx_entities_full_path'"
        ).fetchone()
    )


def _uses_full_path_index(plan):
    return "idx_entities_full_path" in plan[0]


def test_branch_path_lookup_uses_full_path_index_during_resolution(
    tmp_path, monkeypatch
):
    import deputy.tools.core as core

    plans = []
    original = core.resolve_all_inherits

    def recording(conn, *args, **kwargs):
        plans.append(_branch_path_lookup_plan(conn))
        return original(conn, *args, **kwargs)

    monkeypatch.setattr(core, "resolve_all_inherits", recording)
    _make_carrier_project(tmp_path, monkeypatch)

    assert len(plans) == 1
    assert _uses_full_path_index(plans[0]), plans[0]


def test_synced_database_has_planner_statistics(tmp_path, monkeypatch):
    _make_carrier_project(tmp_path, monkeypatch)
    conn = open_database(str(tmp_path / "deputy.db"))

    assert _has_statistics(conn)
    assert _uses_full_path_index(_branch_path_lookup_plan(conn))


@pytest.mark.parametrize("touch_source", [False, True])
def test_sync_without_changes_adds_missing_planner_statistics(
    tmp_path, monkeypatch, touch_source
):
    project, _venv, _site_packages = _make_carrier_project(tmp_path, monkeypatch)
    conn = open_database(str(tmp_path / "deputy.db"))
    conn.execute("DROP TABLE IF EXISTS sqlite_stat1")
    conn.commit()
    conn.close()
    if touch_source:
        source = project / "app.py"
        stat = source.stat()
        os.utime(source, (stat.st_atime, stat.st_mtime + 100))

    conn = _resync(tmp_path)

    assert _has_statistics(conn)
    assert _uses_full_path_index(_branch_path_lookup_plan(conn))


class _RecordingConnection(sqlite3.Connection):
    skip_optimize = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.statements = []

    def execute(self, sql, *args):
        self.statements.append(sql)
        if self.skip_optimize and sql.startswith("PRAGMA optimize"):
            return self.cursor()
        return super().execute(sql, *args)


class _NoOptimizeConnection(_RecordingConnection):
    skip_optimize = True


def _connect_without_statistics(tmp_path, factory):
    db_path = str(tmp_path / "deputy.db")
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TABLE IF EXISTS sqlite_stat1")
    conn.close()
    return sqlite3.connect(db_path, factory=factory)


def test_refresh_planner_statistics_analyzes_when_optimize_adds_none(
    tmp_path, monkeypatch
):
    _make_carrier_project(tmp_path, monkeypatch)
    conn = _connect_without_statistics(tmp_path, _NoOptimizeConnection)

    refresh_planner_statistics(conn)

    assert "ANALYZE" in conn.statements
    assert _has_statistics(conn)
    assert _uses_full_path_index(_branch_path_lookup_plan(conn))


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 46, 0),
    reason="PRAGMA optimize analyzes tables without statistics from SQLite 3.46",
)
def test_refresh_planner_statistics_skips_analyze_when_optimize_suffices(
    tmp_path, monkeypatch
):
    _make_carrier_project(tmp_path, monkeypatch)
    conn = _connect_without_statistics(tmp_path, _RecordingConnection)

    refresh_planner_statistics(conn)

    assert "ANALYZE" not in conn.statements
    assert _has_statistics(conn)


def _hold_write_lock(db_path):
    holder = sqlite3.connect(db_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    return holder


def test_sync_without_changes_does_not_wait_for_another_writer(tmp_path, monkeypatch):
    import deputy.database.sqlite.main as sqlite_main

    _make_carrier_project(tmp_path, monkeypatch)
    refreshes = []
    monkeypatch.setattr(sqlite_main, "refresh_planner_statistics", refreshes.append)
    holder = _hold_write_lock(str(tmp_path / "deputy.db"))
    try:
        run_sync(force=False, sync_deps=False)
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    assert refreshes == []


def test_add_missing_planner_statistics_skips_when_database_is_busy(
    tmp_path, monkeypatch
):
    _make_carrier_project(tmp_path, monkeypatch)
    db_path = str(tmp_path / "deputy.db")
    _connect_without_statistics(tmp_path, sqlite3.Connection).close()
    holder = _hold_write_lock(db_path)
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        started = time.monotonic()
        add_missing_planner_statistics(conn)
        assert time.monotonic() - started < 1
        assert not _has_statistics(conn)
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    add_missing_planner_statistics(conn)
    assert _has_statistics(conn)


def test_sync_without_changes_on_read_only_database_without_statistics(
    tmp_path, monkeypatch
):
    _make_carrier_project(tmp_path, monkeypatch)
    db_path = tmp_path / "deputy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("DROP TABLE IF EXISTS sqlite_stat1")
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    db_path.chmod(0o444)
    try:
        run_sync(force=False, sync_deps=False)
    finally:
        db_path.chmod(0o644)


def test_add_missing_planner_statistics_raises_on_a_damaged_database(
    tmp_path, monkeypatch
):
    import deputy.database.sqlite.main as sqlite_main

    _make_carrier_project(tmp_path, monkeypatch)
    conn = _connect_without_statistics(tmp_path, sqlite3.Connection)

    def refresh(conn):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(sqlite_main, "refresh_planner_statistics", refresh)

    with pytest.raises(sqlite3.DatabaseError):
        add_missing_planner_statistics(conn)


def test_add_missing_planner_statistics_skips_when_disk_is_full(tmp_path, monkeypatch):
    _make_carrier_project(tmp_path, monkeypatch)
    conn = _connect_without_statistics(tmp_path, sqlite3.Connection)
    conn.execute("VACUUM")
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    conn.execute(f"PRAGMA max_page_count = {pages}")

    add_missing_planner_statistics(conn)

    assert not _has_statistics(conn)


def _drop_statistics_and_compact(db_path):
    conn = open_database(db_path)
    conn.execute("DROP TABLE IF EXISTS sqlite_stat1")
    conn.commit()
    conn.execute("VACUUM")
    conn.close()


def _sync_on_a_full_disk(monkeypatch, db_path):
    def open_full_database():
        conn = open_database(db_path)
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count = {pages}")
        return conn

    monkeypatch.setattr("deputy.tools.core._open_database", open_full_database)
    run_sync(force=False, sync_deps=True)
    return open_database(db_path)


def test_mtime_only_sync_keeps_its_writes_when_statistics_hit_a_full_disk(
    tmp_path, monkeypatch
):
    project, _venv, _site_packages = _make_carrier_project(tmp_path, monkeypatch)
    db_path = str(tmp_path / "deputy.db")
    _drop_statistics_and_compact(db_path)
    source = project / "app.py"
    stat = source.stat()
    os.utime(source, (stat.st_atime, stat.st_mtime + 100))

    conn = _sync_on_a_full_disk(monkeypatch, db_path)

    assert not _has_statistics(conn)
    assert get_branch_files(conn, "main")["app.py"][1] == source.stat().st_mtime


def test_sync_without_changes_keeps_its_writes_when_statistics_hit_a_full_disk(
    tmp_path, monkeypatch
):
    _project, _venv, site_packages = _make_carrier_project(tmp_path, monkeypatch)
    _install_package(site_packages, "acme-native", "acme_native", {})
    shutil.rmtree(site_packages / "acme_native")
    db_path = str(tmp_path / "deputy.db")
    _resync(tmp_path).close()
    _drop_statistics_and_compact(db_path)
    shutil.rmtree(site_packages / "acme-native-1.0.dist-info")

    conn = _sync_on_a_full_disk(monkeypatch, db_path)

    assert not _has_statistics(conn)
    assert get_dependency(conn, "acme-native") is None
