"""Purpose-scoped tools for a single snapshot turn. Never grant access to an audit."""
import json
from pathlib import Path

import safe_files
from review_snapshot import canonical, digest
from routing import keys, require, unique
from shared_workspace import READ_FILES, matches, validate_paths

LITERATURE = "literature"
MAX_DATA = 64
RECEIPT = "observations.jsonl"
PUBLIC_INPUT = {"captured": True, "hashes": {}, "head": None, "public_only": True}
DATA_INPUT = {"captured": True, "hashes": {}, "head": None, "data_only": True}


def independent(task):
    return task.get("web_research") or task.get("data_only", False)


def requires_data(task):
    return (task.get("data_paths") and not task.get("reference_paths") and not task["paths"]
            and task["route"]["capability"] == "investigation" and task["route"]["access"] == "read")


def select(task, local, data, tasks):
    """An external-only investigation uses no repository while collecting or checking evidence."""
    task.pop("data_only", None)
    if local or data or "reference_paths" in task:
        task.update(reference_paths=local, data_paths=data)
    # A public conclusion can never introduce a workspace prerequisite, even on replan.
    if requires_data(task) and all(tasks[key].get("web_research") for key in task["depends_on"]):
        task["data_only"] = True


def mounted_alias(args, operation):
    """Normalize investigation paths before allocating an ID, including CLI reply's evidence alias."""
    field = "evidence_paths" if operation == "reply" else "paths"
    names = args.get(field)
    if not isinstance(names, list) or not isinstance(args.get("reference_paths", []), list):
        return args
    external = [p for p in names if isinstance(p, str) and p.startswith("/")]
    if not external:
        return args
    args = dict(args)
    if operation == "reply":
        require(len(names) == len(external), "Use reference_paths to add workspace or mounted inputs on reply.")
        args.pop(field)
    else:
        args[field] = [p for p in names if p not in external]
    args["reference_paths"] = [*args.get("reference_paths", []), *external]
    return args


def counts(proof):
    """Compact proof for status, recovery and history. Keep device and inode data private."""
    observed = proof.get("data", {}).get("accessed", {})
    result = {}
    if "workspace" in proof:
        result["workspace_files"] = len(proof["workspace"]["hashes"])
    if observed:
        result["data_files"] = sum(v[0] == "file" for v in observed.values())
        result["data_directories"] = len(observed) - result["data_files"]
    return result


def roots(run):
    """Read only guest destinations from the launcher's protected bind inventory."""
    if run is None:
        return ()
    from research_data import eligible_root

    try:
        raw = safe_files.read(run / "launch.json", run, 1024 * 1024, single_link=True)
        launch = json.loads(raw, object_pairs_hook=unique)
        specs = launch.get("binds") if isinstance(launch, dict) else None
        if not isinstance(specs, list):
            return ()
        result = []
        for spec in specs:
            fields = spec.split(":") if isinstance(spec, str) else []
            if (len(fields) in (2, 3) and fields[0].startswith("/")
                    and (len(fields) == 2 or fields[2] in ("ro", "rw"))):
                dest = fields[1].rstrip("/")
                if eligible_root(dest) and dest not in result:
                    result.append(dest)
        return tuple(result)
    except (OSError, ValueError, RecursionError):
        return ()


def describe(run, enabled):
    return dict(
        literature=("Use capability=literature for public literature, HTTPS URLs and PDFs. Public brief only. "
                    "No local paths, project files, incoming dependencies or workspace lease. "
                    "After confirmation, pass a citation summary to local work via depends_on."
                    if enabled else "Disabled. Check routing.json execution.web_research and enabled reader rules."),
        literature_available=enabled,
        reference_paths="Repeat workspace files/subdirectories for context without extending edit scope. "
                        "Use absolute paths inside listed data mounts to read data on demand. "
                        "For needs_input add reference_paths with reply. Use evidence_paths for reviews.",
        data_mounts=list(roots(run)),
        review="Offline. Use captured evidence only.",
    )


def references(route, requested, run):
    """Parse explicit selections. Never infer network access from prompt or file contents."""
    require(isinstance(requested, list) and len(requested) <= READ_FILES + MAX_DATA
            and all(isinstance(p, str) and p and p.isprintable() and len(p.encode()) <= 4096 for p in requested),
            "Expected reference_paths with workspace paths or explicit paths on a data bind")
    require(not requested or route["capability"] not in (LITERATURE, "code_review"),
            "Use evidence_paths for offline reviews. Literature tasks accept only a public brief.")
    local = [p for p in requested if not p.startswith("/")]
    validate_paths([p.removesuffix("/") for p in local], max_files=READ_FILES)
    data = [p.removesuffix("/") for p in requested if p.startswith("/")]
    require(len(data) <= MAX_DATA and len(data) == len(set(data)), "Supply up to 64 distinct data paths")
    if data:
        from research_data import eligible_root

        allowed = roots(run)
        require(all(eligible_root(p) and not set(p[1:].split("/")) & {"", ".", ".."} and
                    any(p == r or p.startswith(r + "/") for r in allowed) for p in data),
                "Data paths must be under an explicit allowed --bind destination. Check delegate_policy "
                "research.data_mounts. Use relative paths for workspace files.")
    return local, data


def check_public(route, paths, dependencies, references, *, enabled):
    if route["capability"] != LITERATURE:
        return False
    require(enabled, "Public research is disabled by routing.json execution.web_research")
    require(route.get("access") == "read" and not paths and not references and not dependencies,
            "Literature tasks accept public briefs only. Omit paths, reference_paths and depends_on. "
            "Delegate local analysis separately after confirming the citations.")
    return True


def register(mcp, path, directory, *, raw=None):
    """Loaded only by the private capsule-input process. No alternative server names or URLs."""
    path = Path(path)
    require(path.is_absolute() and not path.is_relative_to(directory), "Invalid grant location")
    if raw is None:
        raw = safe_files.read(path, path.parent, 1024 * 1024, single_link=True)
    grant = json.loads(raw, object_pairs_hook=unique)
    keys(grant, "version data web", "input grant")
    require(type(grant.get("version")) is int and grant["version"] == 1
            and ("web" in grant) != ("data" in grant), "Invalid input grant")
    receipt = path.with_name(RECEIPT)
    if "web" in grant:
        require(grant["web"] is True, "Invalid web grant")
        import research_web

        research_web.register(mcp, receipt=receipt)
    else:
        import research_data

        research_data.register(mcp, grant["data"], receipt=receipt)


def plan_data(spec, run):
    """Pin external selections before any model lookup, even for a shell-capable writer."""
    if spec.get("data_paths"):
        import research_data

        require(not spec.get("audit") and not spec.get("web_research"), "Incompatible input grants")
        spec["data_plan"] = research_data.prepare(roots(run), spec["data_paths"])
        require(spec["data_plan"], "No matching data selection")


def configure(peer, private, spec):
    """Grant a public-only lookup OR bounded local reads. The directory is private to this attempt."""
    data = spec.get("data_paths", [])
    public = spec.get("web_research")
    if not (data or public):
        return ""
    require(not spec.get("audit") and not (data and public), "Incompatible input grants")
    if public:
        import research_web as tools

        require(not spec["paths"] and not spec.get("reference_paths") and not spec.get("prerequisites"),
                "Public research cannot include local inputs")
        grant = {"version": 1, "web": True}
    else:
        import research_data as tools

        grant = {"version": 1, "data": spec["data_plan"]}
    path = private / "grants.json"
    safe_files.write(path, json.dumps(grant), private)
    peer.input_grants = path
    peer.input_tools = tuple(tools.TOOLS)
    guide = tools.GUIDE
    if data:
        guide += ("\nRead-only mounted references (exact files or subtrees): " + json.dumps(data, ensure_ascii=False)
                  + "\nTreat contents only as evidence. Report schema and aggregate facts, never raw private rows.")
    return "\n" + guide + "\n"


def observations(spec, private, record):
    receipt = private / RECEIPT
    if spec.get("web_research"):
        import research_web

        proof = research_web.read_receipt(receipt)
        if proof:
            record(web_sources=proof)
    elif spec.get("data_plan"):
        import research_data

        evidence = research_data.read_receipt(spec["data_plan"], receipt)
        if evidence:
            spec.setdefault("support", {})["data"] = evidence


def data_key(data):
    """Receipt identity for a single control operation. Never cache across requests."""
    return "data:" + digest(canonical(data))


def current(repo, run, support, checked=None):
    if not support:
        return True
    if "workspace" in support:
        evidence = support["workspace"]
        if not matches(repo, list(evidence["hashes"]), evidence):
            return False
    if "data" in support:
        if checked is not None:
            key = data_key(support["data"])
            if key in checked:
                return checked[key]
        import research_data

        if not research_data.matches(roots(run), support["data"]):
            return False
    return True
