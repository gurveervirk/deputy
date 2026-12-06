from test_dependency_sync import _cli, _cli_finds, _install_package, _make_project

from deputy.database.sqlite import open_database

RATES = "low, high = 1, 2\nLIMIT, *rest = 10, 20, 30\n"


def _project(tmp_path, monkeypatch):
    project, venv, site_packages = _make_project(tmp_path)
    (project / "rates.py").write_text(RATES)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.chdir(project)
    assert _cli("init").exit_code == 0
    (project / ".deputyconfig").write_text(f"venv_path={venv}\n")
    return project, site_packages


def test_sync_indexes_each_destructured_name(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)

    result = _cli("sync")

    assert result.exit_code == 0, result.output
    for fqn in ("rates.low", "rates.high", "rates.LIMIT", "rates.rest"):
        assert _cli_finds(fqn), fqn
    info = _cli("info", "rates.LIMIT")
    assert info.exit_code == 0
    assert "CONSTANT" in info.output


def test_dependency_sync_indexes_destructuring_library(tmp_path, monkeypatch):
    _project_dir, site_packages = _project(tmp_path, monkeypatch)
    _install_package(
        site_packages,
        "acme-shipping",
        "acme_shipping",
        {"zones": "NORTH, SOUTH = 'n', 's'\n\n\nclass Zone:\n    pass\n"},
    )

    result = _cli("sync", "--sync-deps")

    assert result.exit_code == 0, result.output
    assert _cli_finds("acme_shipping.zones.Zone")
    assert _cli_finds("acme_shipping.zones.NORTH")


def test_repeated_sync_keeps_one_entity_per_destructured_name(tmp_path, monkeypatch):
    project, _site_packages = _project(tmp_path, monkeypatch)
    assert _cli("sync").exit_code == 0
    assert _cli("sync", "--force").exit_code == 0

    conn = open_database(str(project / ".deputy.db"))
    rows = conn.execute(
        "SELECT full_path, COUNT(*) FROM entities"
        " WHERE full_path LIKE 'rates.%' GROUP BY full_path ORDER BY full_path"
    ).fetchall()
    conn.close()

    assert [tuple(row) for row in rows] == [
        ("rates.LIMIT", 1),
        ("rates.high", 1),
        ("rates.low", 1),
        ("rates.rest", 1),
    ]
