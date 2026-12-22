import os

import pytest

from deputy.database.sqlite import (
    get_branch_files,
    init_schema,
    open_database,
    set_metadata,
)
from deputy.tools.core import run_sync


def _init_project(tmp_path, monkeypatch, files, config=""):
    project = tmp_path / "project"
    for path, source in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)
    project.mkdir(exist_ok=True)
    (tmp_path / ".deputyconfig").write_text(config)
    db_path = str(tmp_path / "deputy.db")
    conn = open_database(db_path)
    init_schema(conn)
    set_metadata(conn, "base_path", str(project))
    conn.commit()
    conn.close()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "deputy.tools.core._open_database", lambda: open_database(db_path)
    )
    monkeypatch.setattr("deputy.tools.core.get_current_branch", lambda: "main")
    run_sync(force=False, sync_deps=False)
    return db_path


def _branch_paths(db_path):
    conn = open_database(db_path)
    rows = conn.execute(
        "SELECT e.full_path FROM entities e "
        "JOIN branch_entities b ON b.entity_id = e.id "
        "WHERE b.branch_name = 'main'"
    ).fetchall()
    files = set(get_branch_files(conn, "main"))
    conn.close()
    return {row[0] for row in rows}, files


@pytest.mark.parametrize("touch_other_file", [False, True])
def test_sync_records_a_deleted_file(tmp_path, monkeypatch, touch_other_file):
    db_path = _init_project(
        tmp_path,
        monkeypatch,
        {
            "project/acme_billing.py": "class Invoice:\n    pass\n",
            "project/acme_shipping.py": "class Parcel:\n    pass\n",
        },
    )
    (tmp_path / "project" / "acme_shipping.py").unlink()
    if touch_other_file:
        billing = tmp_path / "project" / "acme_billing.py"
        stat = billing.stat()
        os.utime(billing, (stat.st_atime, stat.st_mtime + 100))

    run_sync(force=False, sync_deps=False)
    run_sync(force=False, sync_deps=False)

    paths, files = _branch_paths(db_path)
    assert files == {"acme_billing.py"}
    assert "acme_billing.Invoice" in paths
    assert "acme_shipping.Parcel" not in paths


def test_sync_records_a_deleted_file_in_a_generated_root(tmp_path, monkeypatch):
    generated = tmp_path / "generated"
    db_path = _init_project(
        tmp_path,
        monkeypatch,
        {
            "project/acme_billing.py": "class Invoice:\n    pass\n",
            "generated/acme_rates.py": "class Rate:\n    pass\n",
        },
        config=f"generated_roots={generated}\n",
    )
    paths, files = _branch_paths(db_path)
    assert "acme_rates.Rate" in paths
    (generated / "acme_rates.py").unlink()

    run_sync(force=False, sync_deps=False)

    paths, files = _branch_paths(db_path)
    assert files == {"acme_billing.py"}
    assert "acme_rates.Rate" not in paths
