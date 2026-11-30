import json
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from deproc.core.context import Context
from deproc.core.interfaces.parser.models import SemanticContainer
from deproc.core.runtime import EntityRegistry
from deproc.plugins.python.utils.exports import build_module_exports
from deproc.plugins.python.utils.imports import resolve_relative_import_path
from deproc.plugins.python.utils.packages import apply_regular_package_precedence
from rich.tree import Tree

from deputy.core import analysis_scope_from_config, create_context
from deputy.database.sqlite import (
    get_branch_files,
    get_entity_by_id,
    get_entity_ids_by_fqn,
    get_metadata,
    init_schema,
    open_database,
)
from deputy.logger import get_logger
from deputy.utils.config_file import read_config
from deputy.utils.storage import compute_sha256, get_source_files

logger = get_logger("tools.utils")

LANGUAGE_EXTENSIONS = {
    "python": (".py", ".pyi"),
    "java": (".java",),
}


def _language_for_path(path: str) -> str | None:
    lowered = path.lower()
    for lang, exts in LANGUAGE_EXTENSIONS.items():
        for ext in exts:
            if lowered.endswith(ext):
                return lang
    return None


def get_parent_id(entity: dict) -> str | None:
    pid = entity.get("parent_id")
    if pid:
        return pid
    meta = json.loads(entity["metadata_json"])
    return meta.get("parent_id")


def get_containing_module_fqn(conn: sqlite3.Connection, entity_id: str) -> str | None:
    seen: set[str] = set()
    current_id = entity_id
    while current_id and current_id not in seen:
        seen.add(current_id)
        entity = get_entity_by_id(conn, current_id)
        if not entity:
            return None
        if entity["type"] in (
            "PYTHON_MODULE",
            "JAVA_MODULE",
            "PACKAGE",
            "NAMESPACE_PACKAGE",
            "PACKAGE_INFO",
            "COMPILATION_UNIT",
        ):
            return entity["full_path"]
        current_id = get_parent_id(entity)
    return None


def module_is_package(conn: sqlite3.Connection, module_fqn: str) -> bool:
    ids = get_entity_ids_by_fqn(conn, module_fqn)
    for eid in ids:
        entity = get_entity_by_id(conn, eid)
        if entity and entity["type"] == "PACKAGE":
            return True
    return False


def resolve_relative_import(
    conn: sqlite3.Connection, import_stmt: dict, path: str
) -> str | None:
    parent_id = get_parent_id(import_stmt)
    module_fqn = get_containing_module_fqn(conn, parent_id) if parent_id else None
    if not module_fqn:
        return None
    is_package = module_is_package(conn, module_fqn)
    return resolve_relative_import_path(path, module_fqn, is_package)


def resolve_import_alias(
    conn: sqlite3.Connection, alias: dict
) -> tuple[str | None, str | None]:
    meta = json.loads(alias["metadata_json"])
    parent_id = get_parent_id(alias)
    import_name = meta.get("original_name", alias["name"])
    if not parent_id:
        return None, None
    import_stmt = get_entity_by_id(conn, parent_id)
    if not import_stmt:
        return None, None
    path = import_stmt["name"]
    if path and path.startswith("."):
        target_module = resolve_relative_import(conn, import_stmt, path)
    else:
        target_module = path
    if not target_module:
        return None, None
    return target_module, import_name


_DEFAULT_DB = ".deputy.db"


def _resolve_db_path() -> str:
    cfg = read_config()
    db_path = cfg.get("db_path")
    if db_path and os.path.exists(db_path):
        return db_path
    if os.path.exists(_DEFAULT_DB):
        return _DEFAULT_DB
    raise FileNotFoundError("No database found. Run 'deputy init' first.")


def _open_database() -> sqlite3.Connection:
    conn = open_database(_resolve_db_path())
    init_schema(conn)
    conn.commit()
    return conn


def _detect_file_changes(
    files: list,
    tracked: dict[str, tuple[str, float]],
    base_path: str,
    force: bool,
) -> tuple[dict[str, str], set[str], set[str], set[str]]:
    file_hashes: dict[str, str] = {}
    changed: set[str] = set()
    mtime_only: set[str] = set()
    for fmeta in files:
        logical_path = fmeta.logical_path
        record = tracked.get(logical_path)
        if record is not None and record[1] == fmeta.mtime and not force:
            continue
        abs_path = fmeta.absolute_path or os.path.join(base_path, fmeta.path)
        h = compute_sha256(abs_path)
        file_hashes[logical_path] = h
        if record is None or record[0] != h or force:
            logger.debug("file changed: %s (hash mismatch or new)", logical_path)
            changed.add(logical_path)
        else:
            logger.debug("file mtime-only: %s", logical_path)
            mtime_only.add(logical_path)

    deleted = set(tracked.keys()) - {f.logical_path for f in files}
    if deleted:
        logger.debug("files deleted: %s", ", ".join(sorted(deleted)))
    return file_hashes, changed, mtime_only, deleted


def _in_path_order(
    ctx, linked_roots: list[tuple[EntityRegistry, dict[str, str]]]
) -> list[EntityRegistry]:
    rank: dict[tuple[str, str], int] = {}
    for index, root in enumerate(ctx.analysis_scope.roots):
        rank.setdefault((root.kind, os.path.abspath(root.path)), index)
    ordered = sorted(
        (
            (rank.get((meta["root_kind"], meta["root_path"]), len(rank)), position)
            for position, (_, meta) in enumerate(linked_roots)
            if meta["root_kind"] != "declaration"
        )
    )
    return [linked_roots[position][0] for _, position in ordered]


def _process_files(
    ctx,
    files: list,
    base_path: str,
    entity_record_kwargs: dict | None = None,
    context_sink: Callable[[str, Context], None] | None = None,
) -> tuple[list[dict], dict[str, str]]:
    records = []
    relpath_to_fqn = {}
    kwargs_base = entity_record_kwargs or {}

    by_lang: dict[str, list] = {}
    for fmeta in files:
        lang = _language_for_path(fmeta.path)
        if lang is None:
            logger.warning("skipping file with unknown language: %s", fmeta.path)
            continue
        by_lang.setdefault(lang, []).append(fmeta)

    for lang, lang_files in by_lang.items():
        if (
            ctx.analysis_scope.language_selection_explicit
            and lang not in ctx.selected_languages
        ):
            logger.debug("skipping unselected language: %s", lang)
            continue
        parser = ctx.get_parser(lang)
        linker = ctx.get_linker(lang)
        if parser is None or linker is None:
            logger.warning(
                "no %s parser/linker registered, skipping %d files",
                lang,
                len(lang_files),
            )
            continue

        lang_ctx = Context(copy_from=ctx)
        lang_ctx.base_path = base_path
        lang_ctx.source_root_id = None
        lang_ctx.entity_registry = EntityRegistry()
        root_metadata_by_id: dict[str, dict[str, str]] = {}
        container_roots: dict[str, list[dict[str, str]]] = {}
        linked_roots: list[tuple[EntityRegistry, dict[str, str]]] = []
        root_labels: dict[str | None, str] = {}

        files_by_root: dict[tuple[str, str, str], list] = {}
        for fmeta in lang_files:
            root_path = os.path.abspath(fmeta.root_path or base_path)
            root_key = (fmeta.root_id, fmeta.root_kind, root_path)
            files_by_root.setdefault(root_key, []).append(fmeta)

        for (root_id, root_kind, root_path), root_files in sorted(
            files_by_root.items()
        ):
            semantic_root_id = root_id
            if (
                root_id == "project"
                and root_kind == "project"
                and root_path == os.path.abspath(base_path)
            ):
                semantic_root_id = None
            root_ctx = Context(
                copy_from=ctx,
                source_root_id=semantic_root_id,
            )
            root_ctx.base_path = root_path
            root_ctx.entity_registry = EntityRegistry()
            source_files = []
            root_metadata = {
                "root_id": root_id,
                "root_kind": root_kind,
                "root_path": root_path,
            }
            for fmeta in root_files:
                abs_path = fmeta.absolute_path or os.path.join(root_path, fmeta.path)
                logger.debug("parsing: %s", fmeta.logical_path)
                sf = parser.parse_file(abs_path, root_ctx)
                source_files.append(sf)
                root_metadata_by_id[sf.id] = root_metadata
                relpath_to_fqn[fmeta.logical_path] = getattr(
                    sf, "fqn", None
                ) or getattr(sf, "module_name", None)

            logger.debug(
                "linking %d %s source files for root %s",
                len(source_files),
                lang,
                root_id,
            )
            linker.link_files(source_files, root_ctx)
            linked_roots.append((root_ctx.entity_registry, root_metadata))
            root_labels[semantic_root_id] = f"{root_path} [{root_kind}]"

        if lang == "python":
            apply_regular_package_precedence(
                _in_path_order(ctx, linked_roots), root_labels=root_labels
            )
        for registry, root_metadata in linked_roots:
            for entity in registry.values():
                if isinstance(entity, SemanticContainer):
                    container_roots.setdefault(entity.id, []).append(root_metadata)
                else:
                    root_metadata_by_id.setdefault(entity.id, root_metadata)
            lang_ctx.entity_registry.merge_from(registry)

        shared_container_roots: dict[str, list[dict[str, str]]] = {}
        for container_id, contributing in container_roots.items():
            if len(contributing) == 1:
                root_metadata_by_id[container_id] = contributing[0]
            else:
                shared_container_roots[container_id] = sorted(
                    contributing,
                    key=lambda r: (r["root_id"], r["root_kind"], r["root_path"]),
                )

        if context_sink is not None:
            context_sink(lang, lang_ctx)

        module_exports = None
        if lang == "python":
            module_exports = build_module_exports(lang_ctx.entity_registry)

        for entity in list(lang_ctx.entity_registry.values()):
            kwargs = dict(kwargs_base)
            file_path = getattr(entity, "path", None)
            if file_path and file_path.endswith(".pyi"):
                kwargs["is_stub"] = True
            root_metadata = root_metadata_by_id.get(entity.id)
            if entity.id in shared_container_roots:
                root_metadata = {"roots": shared_container_roots[entity.id]}
            elif root_metadata == {
                "root_id": "project",
                "root_kind": "project",
                "root_path": os.path.abspath(base_path),
            }:
                root_metadata = None
            record = _entity_record(
                entity,
                lang_ctx.entity_registry,
                module_exports,
                language=lang,
                root_metadata=root_metadata,
                **kwargs,
            )
            if record:
                records.append(record)

    logger.debug("processed %d records from %d files", len(records), len(files))
    return records, relpath_to_fqn


def _root_order(scope) -> str:
    return json.dumps([[root.kind, root.path] for root in scope.roots])


def _is_stale(conn, branch, base_path):
    scope = analysis_scope_from_config(base_path, read_config())
    ctx = create_context(base_path, conn, scope=scope)
    files = get_source_files(ctx)
    tracked = get_branch_files(conn, branch)

    if not tracked:
        logger.debug("stale check: no tracked files, needs sync")
        return True

    if get_metadata(conn, f"root_order:{branch}") != _root_order(scope):
        logger.debug("stale check: root order changed")
        return True

    current_paths = {f.logical_path for f in files}
    tracked_paths = set(tracked.keys())

    if current_paths != tracked_paths:
        added = current_paths - tracked_paths
        removed = tracked_paths - current_paths
        logger.debug(
            "stale check: files changed (added=%d, removed=%d)",
            len(added),
            len(removed),
        )
        return True

    for fmeta in files:
        record = tracked.get(fmeta.logical_path)
        if record is not None and record[1] != fmeta.mtime:
            logger.debug("stale check: mtime changed for %s", fmeta.path)
            return True

    logger.debug("stale check: up to date")
    return False


@dataclass
class _EntityTreeNode:
    label: str | None = None
    entities: list[str] = field(default_factory=list)
    children: dict[str, "_EntityTreeNode"] = field(default_factory=dict)


def build_entity_tree(results: list[dict], show_fqn: bool = False) -> Tree:
    root = _EntityTreeNode()

    seen: set[tuple[str, ...]] = set()
    for row in results:
        parts = row["full_path"].split(".")
        for i in range(len(parts)):
            seen.add(tuple(parts[:i]))
    for path_parts in seen:
        node = root
        for part in path_parts:
            if part not in node.children:
                node.children[part] = _EntityTreeNode()
            node = node.children[part]

    for row in results:
        parts = row["full_path"].split(".")
        label = f"[bold]{row['type']}[/bold] {row['name']}"
        if show_fqn:
            label += f" [dim]{row['full_path']}[/dim]"
        *parent_parts, last = parts
        node = root
        for part in parent_parts:
            node = node.children[part]
        if last in node.children and node.children[last].label is None:
            node.children[last].label = label
        else:
            node.entities.append(label)

    tree = Tree("Entities")
    _add_tree_node(tree, root)
    return tree


def _add_tree_node(parent: Tree, node: _EntityTreeNode) -> None:
    for label in node.entities:
        parent.add(label)
    for key, child in sorted(node.children.items()):
        branch_label = child.label if child.label else f"[dim]{key}[/dim]"
        branch = parent.add(branch_label)
        _add_tree_node(branch, child)


def _entity_record(
    entity,
    registry,
    module_exports,
    source="project",
    package_name=None,
    is_stub=False,
    language="python",
    root_metadata=None,
) -> dict | None:
    if language == "java":
        from deproc.plugins.java.utils.serialization import entity_to_record
    else:
        from deproc.plugins.python.utils.serialization import entity_to_record

    record = entity_to_record(entity, module_exports=module_exports, registry=registry)

    if record is None:
        return record

    meta = json.loads(record["metadata_json"])
    if source != "project":
        meta["source"] = source

    if source != "project" and package_name:
        meta["package_name"] = package_name

    if source != "project" and is_stub:
        meta["is_stub"] = True

    if root_metadata:
        meta.update(root_metadata)

    record["metadata_json"] = json.dumps(meta, default=str)
    return record
