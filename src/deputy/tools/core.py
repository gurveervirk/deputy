import codecs
import io
import json
import os
import re
import tokenize
import warnings

from deproc.utils.python_env import (
    detect_venv,
    find_site_packages,
    list_installed_packages,
)
from rich.console import Console

from deputy._version import __version__
from deputy.core import analysis_scope_from_config, create_context
from deputy.database.sqlite import (
    clean_orphan_entities,
    clean_stale_inheritance_rows,
    delete_branch_entities,
    delete_branch_file,
    delete_dangling_branch_entities,
    delete_dependency,
    delete_entities_by_package,
    get_branch_files,
    get_dependency,
    get_dependency_entity_ids_by_package,
    get_entities_by_path,
    get_entity_by_id,
    get_entity_by_path,
    get_filtered_entities_by_path,
    get_metadata,
    init_schema,
    list_dependencies,
    open_database,
    set_metadata,
    update_mtime,
    upsert_branch_entities,
    upsert_branch_file,
    upsert_entity,
)
from deputy.database.sqlite import (
    search_entities as db_search_entities,
)
from deputy.logger import get_logger
from deputy.tools.inheritance import (
    clean_inherited_member_entities,
    eager_resolve_all_inherited_members,
    get_class_inheritance_info,
    resolve_all_inherits,
    resolve_entity_through_mro,
)
from deputy.tools.utils import (
    _detect_file_changes,
    _is_stale,
    _open_database,
    _process_files,
    _root_order,
)
from deputy.utils.config_file import read_config, write_config
from deputy.utils.git import get_current_branch
from deputy.utils.storage import get_source_files
from deputy.venv import process_dependency

_ASCII_PROBE = bytes(range(128)) + b"\\n\\u0041+-~{}"

logger = get_logger("tools.core")
console = Console()


def init_database(path: str) -> None:
    conn = open_database(path)
    init_schema(conn)
    set_metadata(conn, "base_path", os.getcwd())
    set_metadata(conn, "deputy_cli_version", __version__)
    conn.commit()
    conn.close()
    if path != ".deputy.db":
        write_config("db_path", os.path.abspath(path))

    venv_path = detect_venv(os.getcwd())
    if venv_path:
        write_config("venv_path", venv_path)


def run_sync(
    force: bool, sync_deps: bool | None = None, force_deps: bool = False
) -> None:
    if force_deps and sync_deps is False:
        raise ValueError("force_deps requires dependency sync; sync_deps is False")
    if force_deps:
        sync_deps = True
    conn = _open_database()
    branch = get_current_branch()
    base_path = get_metadata(conn, "base_path")
    if not base_path:
        base_path = os.getcwd()

    cfg = read_config()
    enable_cache = cfg.get("enable_cache", "false") == "true"
    if enable_cache:
        console.print("[dim]cache: enabled[/dim]")
    scope = analysis_scope_from_config(base_path, cfg)
    ctx = create_context(base_path, conn, enable_cache=enable_cache, scope=scope)
    files = get_source_files(ctx)
    tracked = get_branch_files(conn, branch)

    logger.info(
        "sync started — branch=%s, base=%s, files=%d, force=%s",
        branch,
        base_path,
        len(files),
        force,
    )
    logger.debug("tracked files: %d", len(tracked))

    file_hashes, changed, mtime_only, deleted = _detect_file_changes(
        files, tracked, base_path, force
    )
    root_order_key = f"root_order:{branch}"
    root_order = _root_order(scope)
    root_order_changed = (
        bool(tracked) and get_metadata(conn, root_order_key) != root_order
    )

    logger.debug(
        "changes — new/modified=%d, mtime_only=%d, deleted=%d",
        len(changed),
        len(mtime_only),
        len(deleted),
    )

    dep_ids, deps_changed = _sync_deps_if_needed(
        conn, ctx, base_path, sync_deps, force_deps
    )
    upsert_branch_entities(conn, branch, dep_ids)

    if (
        not changed
        and not deleted
        and not mtime_only
        and not root_order_changed
        and not deps_changed
    ):
        conn.commit()
        conn.close()
        logger.info("sync complete — no project changes")
        return

    if not changed and not root_order_changed and not deps_changed:
        for fmeta in files:
            if fmeta.logical_path in mtime_only:
                update_mtime(conn, branch, fmeta.logical_path, fmeta.mtime)
        conn.commit()
        conn.close()
        logger.info("sync complete — mtime-only update for %d files", len(mtime_only))
        return

    records, _ = _process_files(ctx, files, base_path)

    clean_inherited_member_entities(conn, branch=branch)
    delete_branch_entities(conn, branch)

    for record in records:
        upsert_entity(conn, **record)

    upsert_branch_entities(conn, branch, [r["id"] for r in records])
    upsert_branch_entities(conn, branch, dep_ids)
    python_mro_results = resolve_all_inherits(conn, records, branch=branch)

    for record in records:
        if record["type"] == "CLASS" or (
            record.get("language") == "java"
            and record["type"] in ("INTERFACE", "ENUM", "RECORD")
        ):
            upsert_entity(conn, **record)

    eager_resolve_all_inherited_members(
        conn,
        records,
        branch,
        python_mro_results=python_mro_results,
    )

    upsert_branch_entities(conn, branch, [r["id"] for r in records])
    upsert_branch_entities(conn, branch, dep_ids)

    clean_orphan_entities(conn)
    clean_stale_inheritance_rows(conn, branch_name=branch)

    for d in deleted:
        delete_branch_file(conn, branch, d)

    for fmeta in files:
        if fmeta.logical_path in file_hashes:
            upsert_branch_file(
                conn,
                branch,
                fmeta.logical_path,
                file_hashes[fmeta.logical_path],
                fmeta.mtime,
            )
    set_metadata(conn, root_order_key, root_order)

    conn.commit()
    conn.close()
    logger.info(
        "sync complete — %d entities upserted, %d files processed",
        len(records),
        len(changed),
    )


def _sync_deps_if_needed(
    conn, ctx, base_path, sync_deps_override, force_deps
) -> tuple[list[str], bool]:
    """Sync installed dependencies and return their entity ids.

    Returns:
        The ids, and whether a package that has or had entities was reprocessed
        or removed.
    """
    if sync_deps_override is None:
        sync_deps = read_config().get("sync_deps") == "true"
    else:
        sync_deps = sync_deps_override
    if not sync_deps:
        return [], False

    console.print("[dim]sync_deps: enabled, syncing packages...[/dim]")
    logger.info("dependency sync started")

    file_config = read_config()
    venv_path = detect_venv(base_path, file_config)
    if not venv_path:
        logger.warning("sync_deps enabled but no venv found")
        return [], False

    site_packages = find_site_packages(venv_path)
    if not site_packages:
        logger.warning("sync_deps enabled but site-packages not found in %s", venv_path)
        return [], False

    max_files = int(file_config.get("max_dep_files", "5000"))
    packages = list_installed_packages(site_packages)
    logger.info(
        "dependency sync — %d packages found in %s", len(packages), site_packages
    )
    tracked_deps = {p["package_name"] for p in list_dependencies(conn)}
    entity_ids_by_package = get_dependency_entity_ids_by_package(conn)
    current_names = set()
    all_ids: list[str] = []
    changed = False
    for pkg in packages:
        current_names.add(pkg.name)
        logger.debug(
            "processing dependency: %s@%s (%d modules)",
            pkg.name,
            pkg.version,
            len(pkg.top_level_modules),
        )
        tracked = get_dependency(conn, pkg.name)
        if (
            not force_deps
            and tracked
            and tracked["version"] == pkg.version
            and tracked.get("last_modified") == pkg.mtime
        ):
            existing = entity_ids_by_package.get(pkg.name)
            if existing:
                all_ids.extend(existing)
                continue
        ids = process_dependency(
            pkg.name,
            pkg.install_path,
            pkg.top_level_modules,
            pkg.version,
            ctx,
            conn,
            max_files,
            last_modified=pkg.mtime,
        )
        all_ids.extend(ids)
        if ids or entity_ids_by_package.get(pkg.name):
            changed = True
    for name in tracked_deps - current_names:
        logger.info("removing stale dependency: %s", name)
        if entity_ids_by_package.get(name):
            changed = True
        delete_entities_by_package(conn, name)
        delete_dependency(conn, name)
    delete_dangling_branch_entities(conn)

    logger.info("dependency sync complete — %d packages synced", len(packages))
    return all_ids, changed


def search_entities(
    pattern: str,
    type_filter: list[str] | None = None,
    language: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    exact: bool = False,
    name_only: bool = False,
) -> list[dict]:
    conn = _open_database()
    branch = get_current_branch()

    cfg = read_config()
    if cfg.get("auto_sync", "false") == "true":
        console.print("[dim]auto_sync: checking for changes...[/dim]")
        base_path = get_metadata(conn, "base_path") or os.getcwd()
        try:
            if _is_stale(conn, branch, base_path):
                console.print("[dim]auto_sync: project changed, running sync...[/dim]")
                run_sync(force=False)
        except Exception:
            logger.warning(
                "auto_sync check failed, proceeding with existing data", exc_info=True
            )

    results = db_search_entities(
        conn,
        pattern,
        branch_name=branch,
        type_filter=type_filter,
        language=language,
        limit=limit,
        offset=offset,
        exact=exact,
        name_only=name_only,
    )
    logger.debug("search for %r returned %d results", pattern, len(results))
    conn.close()
    return results


def _compute_source(entity: dict, conn) -> str:
    meta = json.loads(entity["metadata_json"])
    if entity["type"] in (
        "PYTHON_MODULE",
        "JAVA_MODULE",
        "PACKAGE",
        "NAMESPACE_PACKAGE",
        "PACKAGE_INFO",
        "COMPILATION_UNIT",
    ):
        return meta.get("path", "")
    if entity["type"] == "INHERITED_MEMBER":
        target_id = meta.get("target_entity_id")
        if target_id:
            target = get_entity_by_id(conn, target_id)
            if target:
                return _compute_source(target, conn)
        return ""
    lineno = meta.get("lineno", "")
    if not lineno:
        return ""
    sid = meta.get("source_id")
    if sid:
        src = get_entity_by_id(conn, sid)
        if src:
            src_meta = json.loads(src["metadata_json"])
            path = src_meta.get("path", "")
            if path:
                return f"{path}:{lineno}"
    return ""


def _get_source_file_path(entity: dict, conn, base_path: str) -> str | None:
    meta = json.loads(entity["metadata_json"])
    if entity["type"] in (
        "PYTHON_MODULE",
        "JAVA_MODULE",
        "PACKAGE",
        "NAMESPACE_PACKAGE",
        "PACKAGE_INFO",
        "COMPILATION_UNIT",
    ):
        path = meta.get("path", "")
        source_root = meta.get("root_path", base_path)
    else:
        sid = meta.get("source_id")
        if sid:
            src = get_entity_by_id(conn, sid)
            src_meta = json.loads(src["metadata_json"]) if src else {}
            path = src_meta.get("path", "")
            source_root = src_meta.get("root_path", base_path)
        else:
            path = ""
            source_root = base_path
    if not path:
        return None
    full = os.path.join(source_root, path) if not os.path.isabs(path) else path
    return full if os.path.isfile(full) else None


def _read_source_lines(file_path: str) -> list[str]:
    """Return the file's lines, decoded the way deproc decodes Python source."""
    with open(file_path, "rb") as f:
        data = f.read()
    encoding = "utf-8"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            declared = _declared_encoding(data)
        except SyntaxError:
            declared = "utf-8"
        if _is_ascii_compatible(declared):
            encoding = declared
    try:
        text = _read_text(data, encoding)
    except UnicodeError:
        text = _read_text(data, "utf-8")
    content = text.encode("utf-8", errors="replace").decode("utf-8")
    return io.StringIO(content).readlines()


def _read_text(data: bytes, encoding: str) -> str:
    return io.TextIOWrapper(
        io.BytesIO(data), encoding=encoding, errors="replace"
    ).read()


def _declared_encoding(data: bytes) -> str:
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
    except SyntaxError:
        if data.startswith(codecs.BOM_UTF8):
            raise
        head = b"".join(data.splitlines(keepends=True)[:2])
        masked = re.sub(rb"[\x80-\xff]", b"?", head)
        encoding, _ = tokenize.detect_encoding(io.BytesIO(masked).readline)
    return encoding


def _is_ascii_compatible(encoding: str) -> bool:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return _ASCII_PROBE.decode(encoding) == _ASCII_PROBE.decode("ascii")
    except (LookupError, UnicodeError):
        return False


def _extract_source_text(entity: dict, conn, base_path: str) -> dict[str, str]:
    meta = json.loads(entity["metadata_json"])
    file_path = _get_source_file_path(entity, conn, base_path)
    if not file_path:
        return {}
    try:
        lines = _read_source_lines(file_path)
    except OSError:
        return {}
    result = {}
    for key in ("signature", "arguments", "return_type", "docstring"):
        lineno_key = f"{key}_lineno"
        end_lineno_key = f"{key}_end_lineno"
        if lineno_key in meta and end_lineno_key in meta:
            start = meta[lineno_key] - 1
            end = meta[end_lineno_key]
            text = "".join(lines[start:end]).strip()
            if text:
                result[key] = text
    return result


def get_entity_info(
    full_path: str,
    all_matches: bool = False,
    type_filter: str | None = None,
    lineno: int | None = None,
    extract: bool = False,
) -> dict | list[dict] | None:
    conn = _open_database()
    branch = get_current_branch()

    cfg = read_config()
    if cfg.get("auto_sync", "false") == "true":
        console.print("[dim]auto_sync: checking for changes...[/dim]")
        base_path = get_metadata(conn, "base_path") or os.getcwd()
        try:
            if _is_stale(conn, branch, base_path):
                console.print("[dim]auto_sync: project changed, running sync...[/dim]")
                run_sync(force=False)
        except Exception:
            logger.warning(
                "auto_sync check failed, proceeding with existing data", exc_info=True
            )

    if type_filter or lineno is not None:
        results = get_filtered_entities_by_path(
            conn, full_path, branch_name=branch, type_filter=type_filter, lineno=lineno
        )
    else:
        results = get_entities_by_path(conn, full_path, branch_name=branch)

    if not results:
        if type_filter or lineno:
            any_entity = get_entity_by_path(conn, full_path, branch_name=branch)
            if any_entity is not None:
                conn.close()
                return [] if all_matches else None
        entity, _ = resolve_entity_through_mro(conn, full_path)
        if entity is not None:
            results = [entity]
        else:
            conn.close()
            return [] if all_matches else None

    base_path = get_metadata(conn, "base_path") or os.getcwd()
    for i, row in enumerate(results):
        if row["type"] == "INHERITED_MEMBER":
            meta = json.loads(row["metadata_json"])
            target_id = meta.get("target_entity_id")
            if target_id:
                target = get_entity_by_id(conn, target_id)
                if target:
                    target = dict(target)
                    inherited_from = meta.get("inherited_from", "")
                    mro_depth = meta.get("mro_depth", 0)
                    target["_inherited_from"] = inherited_from
                    target["_mro_depth"] = mro_depth
                    target["_source"] = _compute_source(target, conn)
                    target["inherited_via_alias"] = row["full_path"]
                    if extract:
                        target["_extracted"] = _extract_source_text(
                            target, conn, base_path
                        )
                    results[i] = target
                    continue
        row["_source"] = _compute_source(row, conn)
        if extract:
            row["_extracted"] = _extract_source_text(row, conn, base_path)
        if row["type"] == "CLASS":
            try:
                row["_inheritance_info"] = get_class_inheritance_info(conn, row["id"])
            except Exception:
                logger.debug(
                    "failed to compute inheritance info for %s",
                    row["full_path"],
                    exc_info=True,
                )

    conn.close()

    if all_matches:
        return results

    result = results[0]
    result["_match_count"] = len(results)
    return result
