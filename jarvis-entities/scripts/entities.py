"""Read-only Datamap helper for Jarvis agents, skills, tools and MCP servers.

``context`` resolves an entity's reference closure in one environment and dumps
every editable text field to its own file. ``diff`` compares the closure across
two environments (dev vs prod by default) and reports drift per entity. ``refs``
prints a reference list (``allowed_tools``, ``skills``, ``mcp_servers``) with
the name of every ID, for README steps and review diffs.

Base URLs come from the datamap repo's ``datamap-api`` skill
(``bruno/environments``). Tokens for dev and prod are read from 1Password with
``op read``; ``bruno/.env`` is the fallback when ``op`` is missing or fails. The
datamap clone is ``$DATAMAP_REPO``, else the current repo or a sibling
``datamap`` of it. Run with the datamap venv:

    <datamap>/.venv/bin/python3 entities.py context <instance_id> -e dev
    <datamap>/.venv/bin/python3 entities.py diff <instance_id>
    <datamap>/.venv/bin/python3 entities.py refs <instance_id> allowed_tools new.json
"""

import difflib
import importlib.util
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Annotated, Any

import httpx
import typer

CALL_PY_REL = Path(".cursor/skills/datamap-api/scripts/call.py")
OUT_ROOT = Path("/tmp/jarvis-entities")
OP_TOKEN_REFS = {
    "dev": "op://Personal/Jarvis dev/API_TOKEN",
    "prod": "op://Personal/Jarvis prod/API_TOKEN",
}
JARVIS_SYSTEM_USER = "ffffffff-ffff-4fff-8fff-ffffffffffff"
BOOKKEEPING_KEYS = frozenset(
    {
        "uid",
        "instance_id",
        "created_at",
        "created_by",
        "updated_at",
        "merge_of",
        "completeness_score",
    }
)


@dataclass(frozen=True)
class Kind:
    """One Datamap entity type that makes up a Jarvis agent."""

    key: str
    schema_id: str
    name_key: str
    text_fields: tuple[str, ...]
    ref_fields: tuple[str, ...] = ()


KINDS: dict[str, Kind] = {
    k.schema_id: k
    for k in (
        Kind(
            "agent",
            "AI_agent.json",
            "agent_name",
            ("description", "system_prompt"),
            ("skills", "allowed_tools", "mcp_servers"),
        ),
        Kind(
            "skill",
            "AI_agent_skill.json",
            "skill_name",
            ("description", "prompt"),
            ("allowed_tools",),
        ),
        Kind("tool", "AI_tools.json", "tool_name", ("description",)),
        Kind("mcp", "MCP_server.json", "server_name", ("description",)),
    )
}


def _find_call_py() -> Path:
    """Locate datamap's ``datamap-api`` script: env var, current repo, or sibling."""
    if env_repo := os.environ.get("DATAMAP_REPO"):
        candidates = [Path(env_repo).expanduser()]
    else:
        cwd = Path.cwd()
        candidates = [p for d in (cwd, *cwd.parents) for p in (d, d / "datamap")]
    for repo in candidates:
        if (repo / CALL_PY_REL).is_file():
            return repo / CALL_PY_REL
    raise SystemExit(
        f"datamap-api skill ({CALL_PY_REL}) not found in DATAMAP_REPO, the current "
        "repo or a sibling 'datamap' clone; set DATAMAP_REPO"
    )


def _load_call_module() -> ModuleType:
    call_py = _find_call_py()
    spec = importlib.util.spec_from_file_location("datamap_call", call_py)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {call_py}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


datamap_call = _load_call_module()
app = typer.Typer(add_completion=False, no_args_is_help=True)


@dataclass
class Entity:
    """A Datamap instance of one of the Jarvis kinds."""

    raw: dict[str, Any]

    @property
    def kind(self) -> Kind:
        return KINDS[self.raw["json_schema_id"]]

    @property
    def id(self) -> str:
        return str(self.raw["instance_id"])

    @property
    def data(self) -> dict[str, Any]:
        data = self.raw.get("data")
        return data if isinstance(data, dict) else {}

    @property
    def name(self) -> str:
        return str(self.data.get(self.kind.name_key) or f"<unnamed {self.id[:8]}>")

    @property
    def shared(self) -> bool:
        return str(self.raw.get("user_id")) == JARVIS_SYSTEM_USER

    @property
    def label(self) -> str:
        return f"{self.kind.key}:{self.name}"

    def refs(self, ref_field: str) -> list[str]:
        return [str(r) for r in (self.data.get(ref_field) or [])]


@dataclass
class Env:
    """Every Jarvis-kind instance visible to the token in one environment."""

    name: str
    by_id: dict[str, Entity] = field(default_factory=dict)

    def by_name(self, kind: Kind, name: str) -> Entity | None:
        """Shared instance of ``kind`` called ``name`` (personal ones never match)."""
        for entity in self.by_id.values():
            if entity.kind == kind and entity.shared and entity.name == name:
                return entity
        return None

    def closure(self, roots: list[str]) -> tuple[list[Entity], dict[str, list[str]]]:
        """Entities reachable from ``roots`` (BFS order) and dangling references."""
        order: list[Entity] = []
        dangling: dict[str, list[str]] = {}
        queue, seen = list(roots), set(roots)
        while queue:
            entity = self.by_id.get(queue.pop(0))
            if entity is None:
                continue
            order.append(entity)
            for ref_field in entity.kind.ref_fields:
                for ref_id in entity.refs(ref_field):
                    if ref_id not in self.by_id:
                        dangling.setdefault(f"{entity.label}.{ref_field}", []).append(
                            ref_id
                        )
                    elif ref_id not in seen:
                        seen.add(ref_id)
                        queue.append(ref_id)
        return order, dangling

    def ref_name(self, ref_id: str) -> str:
        entity = self.by_id.get(ref_id)
        return entity.label if entity else f"<missing {ref_id}>"


def _op_token(env_name: str) -> str | None:
    """Token for ``env_name`` from 1Password, or None when unavailable."""
    ref = OP_TOKEN_REFS.get(env_name)
    if ref is None or shutil.which("op") is None:
        return None
    result = subprocess.run(
        ["op", "read", ref], capture_output=True, text=True, check=False
    )
    token = result.stdout.strip()
    if result.returncode != 0 or not token:
        typer.echo(
            f"1Password: cannot read {ref}, falling back to bruno/.env "
            f"({result.stderr.strip()})",
            err=True,
        )
        return None
    return token


def _connect(env_name: str) -> tuple[str, httpx.Client]:
    """Base URL from bruno, token from 1Password with bruno/.env as fallback."""
    variables = datamap_call._resolve_variables(env_name)
    token = _op_token(env_name) or datamap_call._resolve_token(variables)
    client = httpx.Client(
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
    )
    return variables.get("baseUrl", ""), client


def _match(entity: Entity, other: Env) -> Entity | None:
    """Counterpart of ``entity`` in ``other``: same ID, else same name if shared."""
    return other.by_id.get(entity.id) or (
        other.by_name(entity.kind, entity.name) if entity.shared else None
    )


def _load_env(env_name: str) -> Env:
    base_url, client = _connect(env_name)
    env = Env(env_name)
    with client:
        for schema_id in KINDS:
            body = {"json_schema_id": schema_id, "owner_scope": {"type": "all"}}
            resp: httpx.Response = datamap_call._request(
                client, "POST", f"{base_url}/instance/list", json.dumps(body).encode()
            )
            if resp.status_code != 200:
                raise SystemExit(
                    f"{env_name} /instance/list {schema_id}: HTTP {resp.status_code} "
                    f"{resp.text[:300]}"
                )
            for raw in resp.json().get("instances", []):
                env.by_id[str(raw["instance_id"])] = Entity(raw)
    return env


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_") or "unnamed"


def _scratch_dir(run: str | None, env: Env, instance_ids: list[str], leaf: str) -> Path:
    """``/tmp/jarvis-entities/<run>/.scratch/<leaf>``.

    ``run`` defaults to the first root's name, plus ``+N`` for further roots.
    """
    if not run:
        name = _slug(env.by_id[instance_ids[0]].name)
        extra = len(dict.fromkeys(instance_ids)) - 1
        run = f"{name}+{extra}" if extra else name
    path = OUT_ROOT / _slug(run) / ".scratch" / leaf
    path.mkdir(parents=True, exist_ok=True)
    return path


def _stems(entities: list[Entity]) -> dict[str, str]:
    """File stem per entity id, suffixed with the short id on name collisions."""
    stems: dict[str, str] = {}
    used: set[str] = set()
    for entity in entities:
        stem = f"{entity.kind.key}.{_slug(entity.name)}"
        if stem in used:
            stem = f"{stem}-{entity.id[:8]}"
        used.add(stem)
        stems[entity.id] = stem
    return stems


def _location(entity: Entity) -> str:
    loc = entity.data.get("location_config")
    if not isinstance(loc, dict):
        return ""
    match loc.get("type"):
        case "system":
            method = loc.get("method") or entity.name
            return f"system {loc.get('module_path')}:{method}"
        case "rest_api":
            return f"rest_api {loc.get('method')} {loc.get('url')}"
        case "mcp":
            return f"mcp {loc.get('server')}/{loc.get('tool_name')}"
        case other:
            return f"{other}"


def _describe(entity: Entity) -> str:
    owner = "shared" if entity.shared else f"owner={entity.raw.get('user_id')}"
    parts = [entity.label, entity.id, owner]
    if status := entity.data.get("status"):
        parts.append(f"status={status}")
    if location := _location(entity):
        parts.append(location)
    return "  ".join(parts)


def _print_tree(
    env: Env, root: str, depth: int = 0, seen: set[str] | None = None
) -> None:
    seen = seen if seen is not None else set()
    entity = env.by_id.get(root)
    if entity is None:
        typer.echo(f"{'  ' * depth}<missing {root}>")
        return
    suffix = "  (see above)" if entity.id in seen else ""
    typer.echo(f"{'  ' * depth}{_describe(entity)}{suffix}")
    if suffix:
        return
    seen.add(entity.id)
    for ref_field in entity.kind.ref_fields:
        for ref_id in entity.refs(ref_field):
            _print_tree(env, ref_id, depth + 1, seen)


def _write_entity_files(out: Path, stem: str, entity: Entity) -> None:
    (out / f"{stem}.json").write_text(
        json.dumps(entity.raw, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for text_field in entity.kind.text_fields:
        value = entity.data.get(text_field)
        if isinstance(value, str):
            (out / f"{stem}.{text_field}.txt").write_text(value, encoding="utf-8")


@app.command()
def context(
    instance_ids: Annotated[list[str], typer.Argument(help="Agent/skill/tool IDs")],
    env: Annotated[str, typer.Option("--env", "-e")] = "dev",
    run: Annotated[str | None, typer.Option("--run", "-r", help="Run folder")] = None,
) -> None:
    """Resolve the reference closure and dump each entity to files."""
    loaded = _load_env(env)
    unknown = [i for i in instance_ids if i not in loaded.by_id]
    if unknown:
        raise SystemExit(f"not an agent/skill/tool/mcp instance on {env}: {unknown}")
    entities, dangling = loaded.closure(instance_ids)
    target = _scratch_dir(run, loaded, instance_ids, env)
    stems = _stems(entities)
    for entity in entities:
        _write_entity_files(target, stems[entity.id], entity)

    typer.echo(f"# {env} closure ({len(entities)} entities)\n")
    for root in instance_ids:
        _print_tree(loaded, root)
    personal = [e for e in entities if not e.shared]
    if personal:
        typer.echo("\nNot shared (user-owned; not promotable by promote_entities.py):")
        for entity in personal:
            typer.echo(f"  {entity.label}  owner={entity.raw.get('user_id')}")
    if dangling:
        typer.echo("\nWARNING references resolving to nothing:")
        for label, ids in dangling.items():
            typer.echo(f"  {label}: {ids}")
    typer.echo(f"\nfiles: {target}")


def _env_neutral(value: Any) -> Any:
    """``value`` with dev/prod host segments in URLs replaced by a placeholder."""
    dumped = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return re.sub(r"(://[^/\s\"]*?)\b(dev|prod)\b", r"\1<env>", dumped)


def _unordered(value: Any) -> Any:
    """``value`` with lists of scalars sorted; lists of objects keep their order."""
    if isinstance(value, dict):
        return {k: _unordered(v) for k, v in value.items()}
    if isinstance(value, list):
        items = [_unordered(v) for v in value]
        if all(v is None or isinstance(v, str | int | float | bool) for v in items):
            return sorted(items, key=lambda v: json.dumps(v, sort_keys=True))
        return items
    return value


def _compare_value(src: Any, dst: Any) -> list[str]:
    if isinstance(src, str) and isinstance(dst, str):
        return list(
            difflib.unified_diff(src.splitlines(), dst.splitlines(), lineterm="")
        )
    src_lines = json.dumps(
        src, ensure_ascii=False, indent=2, sort_keys=True
    ).splitlines()
    dst_lines = json.dumps(
        dst, ensure_ascii=False, indent=2, sort_keys=True
    ).splitlines()
    return list(difflib.unified_diff(src_lines, dst_lines, lineterm=""))


def _ref_drift(a: Entity, b: Entity, src: Env, dst: Env) -> list[str]:
    lines: list[str] = []
    for ref_field in a.kind.ref_fields:
        src_names = {src.ref_name(r) for r in a.refs(ref_field)}
        dst_names = {dst.ref_name(r) for r in b.refs(ref_field)}
        if only_dst := sorted(dst_names - src_names):
            lines.append(f"{ref_field} only on {dst.name}: {only_dst}")
        if only_src := sorted(src_names - dst_names):
            lines.append(f"{ref_field} only on {src.name}: {only_src}")
    return lines


@app.command()
def diff(
    instance_ids: Annotated[list[str], typer.Argument(help="IDs on the source env")],
    source: Annotated[str, typer.Option("--source", "-s")] = "dev",
    target: Annotated[str, typer.Option("--target", "-t")] = "prod",
    run: Annotated[str | None, typer.Option("--run", "-r", help="Run folder")] = None,
) -> None:
    """Compare the closure on SOURCE against TARGET (matched by ID, then name)."""
    src, dst = _load_env(source), _load_env(target)
    unknown = [i for i in instance_ids if i not in src.by_id]
    if unknown:
        raise SystemExit(f"not an agent/skill/tool/mcp instance on {source}: {unknown}")

    src_entities, src_dangling = src.closure(instance_ids)
    dst_roots = [m.id for i in instance_ids if (m := _match(src.by_id[i], dst))]
    dst_entities, dst_dangling = dst.closure(dst_roots)

    out_dir = _scratch_dir(run, src, instance_ids, f"diff-{source}-{target}")
    stems = _stems(src_entities)

    typer.echo(
        f"# {source} -> {target}  ({len(src_entities)} vs {len(dst_entities)})\n"
    )
    matched_dst: set[str] = set()
    for a in src_entities:
        b = _match(a, dst)
        if b is None:
            typer.echo(f"ONLY ON {source.upper()}  {_describe(a)}")
            continue
        matched_dst.add(b.id)
        header = f"{a.label}"
        if a.id != b.id:
            header += f"  (matched by name: {target} id {b.id})"
        changed: list[str] = []
        env_specific: list[str] = []
        reordered: list[str] = []
        for key in sorted(
            {*a.data, *b.data} - BOOKKEEPING_KEYS - set(a.kind.ref_fields)
        ):
            src_value, dst_value = a.data.get(key), b.data.get(key)
            if src_value == dst_value:
                continue
            if _env_neutral(src_value) == _env_neutral(dst_value):
                env_specific.append(key)
                continue
            if _env_neutral(_unordered(src_value)) == _env_neutral(
                _unordered(dst_value)
            ):
                reordered.append(key)
                continue
            changed.append(key)
            lines = _compare_value(a.data.get(key), b.data.get(key))
            path = out_dir / f"{stems[a.id]}.{key}.diff"
            path.write_text(
                f"--- {source}\n+++ {target}\n" + "\n".join(lines[2:]) + "\n",
                encoding="utf-8",
            )
        refs = _ref_drift(a, b, src, dst)
        if env_specific:
            header += f"  [env-specific URLs only in: {env_specific}]"
        if reordered:
            header += f"  [list order only in: {reordered}]"
        if not changed and not refs:
            typer.echo(f"IN SYNC  {header}")
            continue
        newer = (
            target
            if str(b.raw.get("updated_at")) > str(a.raw.get("updated_at"))
            else source
        )
        typer.echo(f"DRIFT  {header}  (last edited on {newer})")
        if changed:
            typer.echo(f"  fields: {changed}")
        for line in refs:
            typer.echo(f"  {line}")

    for b in dst_entities:
        if b.id not in matched_dst and _match(b, src) is None:
            typer.echo(f"ONLY ON {target.upper()}  {_describe(b)}")
        elif b.id not in matched_dst:
            typer.echo(
                f"REACHABLE ONLY ON {target.upper()}  {b.label} "
                f"(exists on {source} but not referenced there)"
            )

    for env_name, dangling in ((source, src_dangling), (target, dst_dangling)):
        for label, ids in dangling.items():
            typer.echo(f"WARNING {env_name} {label} resolves to nothing: {ids}")
    typer.echo(f"\ndiff files: {out_dir}")


@app.command()
def refs(
    instance_id: Annotated[str, typer.Argument(help="Agent/skill being edited")],
    ref_field: Annotated[
        str, typer.Argument(help="allowed_tools, skills or mcp_servers")
    ],
    new_file: Annotated[Path, typer.Argument(help="JSON list of the new IDs")],
    env: Annotated[str, typer.Option("--env", "-e")] = "dev",
    other: Annotated[
        str | None,
        typer.Option("--other", "-o", help="Flag IDs that differ on this env"),
    ] = None,
    diff_out: Annotated[
        Path | None,
        typer.Option("--diff-out", help="Write a name-annotated review diff"),
    ] = None,
    table_out: Annotated[
        Path | None,
        typer.Option(
            "--table-out", help="Write an add/remove/keep table by name and ID"
        ),
    ] = None,
) -> None:
    """Name every ID of a new reference list, as README-ready bullets.

    Marks IDs added or removed against the live value, attached entities whose
    status is not ``production``, and IDs that differ on ``--other``.
    """
    loaded = _load_env(env)
    entity = loaded.by_id.get(instance_id)
    if entity is None:
        raise SystemExit(
            f"not an agent/skill/tool/mcp instance on {env}: {instance_id}"
        )
    if ref_field not in entity.kind.ref_fields:
        raise SystemExit(f"{entity.label} has no reference field {ref_field!r}")
    new_value = json.loads(new_file.read_text(encoding="utf-8"))
    if not isinstance(new_value, list):
        raise SystemExit(f"{new_file} is not a JSON list")
    new_ids = [str(i) for i in new_value]
    current_ids = entity.refs(ref_field)
    other_env = _load_env(other) if other else None

    def bullet(ref_id: str, change: str) -> str:
        ref = loaded.by_id.get(ref_id)
        if ref is None:
            parts = [f"- `<missing on {env}>` `{ref_id}`"]
        else:
            parts = [f"- `{ref.name}` `{ref_id}`"]
            status = ref.data.get("status")
            if status and status != "production":
                parts.append(f"status {status}")
            if other_env is not None:
                counterpart = _match(ref, other_env)
                if counterpart is None:
                    parts.append(f"missing on {other}")
                elif counterpart.id != ref_id:
                    parts.append(f"{other} id `{counterpart.id}`")
        if change:
            parts.append(f"**{change}**")
        return " · ".join(parts)

    typer.echo(f"{entity.label} ({entity.id}) {ref_field} on {env}:")
    for ref_id in new_ids:
        typer.echo(bullet(ref_id, "" if ref_id in current_ids else "added"))
    for ref_id in current_ids:
        if ref_id not in new_ids:
            typer.echo(bullet(ref_id, "removed"))

    if diff_out is not None:

        def annotated(ids: list[str]) -> list[str]:
            return [f"{i}  {loaded.ref_name(i)}" for i in ids]

        lines = difflib.unified_diff(
            annotated(current_ids),
            annotated(new_ids),
            fromfile="current",
            tofile="new",
            lineterm="",
        )
        diff_out.parent.mkdir(parents=True, exist_ok=True)
        diff_out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        typer.echo(f"\nreview diff: {diff_out}")

    if table_out is not None:

        def row(action: str, ref_id: str) -> tuple[str, str, str, str, str]:
            ref = loaded.by_id.get(ref_id)
            name = ref.name if ref else f"<missing on {env}>"
            display = str(ref.data.get("name") or "") if ref else ""
            status = ref.data.get("status") if ref else None
            note = f"status {status}" if status and status != "production" else ""
            return action, name, display, ref_id, note

        removed = [i for i in current_ids if i not in new_ids]
        rows = [
            ("", "NAME", "DISPLAY NAME", "ID", ""),
            *(row("ADD", i) for i in new_ids if i not in current_ids),
            *(row("REMOVE", i) for i in removed),
            *(row("keep", i) for i in new_ids if i in current_ids),
        ]
        name_width = max(len(r[1]) for r in rows)
        display_width = max(len(r[2]) for r in rows)
        id_width = max(len(r[3]) for r in rows)
        body = [
            f"{a:<7} {n:<{name_width}}  {d:<{display_width}}  {i:<{id_width}}  {note}".rstrip()
            for a, n, d, i, note in rows
        ]
        header = (
            f"{entity.label} ({entity.id}) {ref_field} on {env}: "
            f"{len(new_ids)} after the change (ADD + keep)"
        )
        table_out.parent.mkdir(parents=True, exist_ok=True)
        table_out.write_text("\n".join([header, "", *body]) + "\n", encoding="utf-8")
        typer.echo(f"table: {table_out}")


if __name__ == "__main__":
    app()
