"""Owner-selected cross-file evidence, not inferred call graphs or defects."""

import re


ROLES = frozenset({"caller", "producer", "consumer", "selector", "test"})
MAX_CONTRACT_CASES = 128


def validate_cases(spec):
    cases = spec.get("contract_cases", [])
    if not isinstance(cases, list) or len(cases) > MAX_CONTRACT_CASES:
        raise ValueError(f"contract_cases needs at most {MAX_CONTRACT_CASES} reviewed cases")
    ids = set()
    for case in cases:
        if (not isinstance(case, dict) or set(case) != {"id", "question", "sources"}
                or not isinstance(case["id"], str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", case["id"])
                or case["id"] in ids):
            raise ValueError("contract case needs a unique safe id and explicit fields")
        ids.add(case["id"])
        if (not isinstance(case["question"], str)
                or not 1 <= len(case["question"]) <= 1600):
            raise ValueError("contract case needs a bounded owner question")
        sources = case["sources"]
        if not isinstance(sources, list) or not 3 <= len(sources) <= 6:
            raise ValueError("contract case needs 3..6 explicit source selections")
        selections, roles, paths = set(), set(), set()
        for source in sources:
            if (not isinstance(source, dict)
                    or set(source) != {"role", "path", "definition", "max_lines"}):
                raise ValueError("contract source needs role/path/definition/max_lines")
            path, name, count = source["path"], source["definition"], source["max_lines"]
            if (not isinstance(source["role"], str) or source["role"] not in ROLES
                    or not isinstance(path, str) or not path.endswith(".py")
                    or len(path) > 512 or path.startswith("/")
                    or any(part in {"", ".", ".."} for part in path.split("/"))
                    or any(char in path for char in "\\:*?[]")
                    or any(ord(char) < 32 or ord(char) == 127 for char in path)
                    or not isinstance(name, str) or len(name) > 127
                    or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?", name)
                    or type(count) is not int or not 20 <= count <= 160):
                raise ValueError("invalid Python contract source selection")
            selection = (path, name)
            if selection in selections:
                raise ValueError("contract case repeats a source definition")
            selections.add(selection)
            roles.add(source["role"])
            paths.add(path)
        if (not {"caller", "test"}.issubset(roles)
                or not roles.intersection({"producer", "consumer"}) or len(paths) < 2):
            raise ValueError("contract case needs caller, producer/consumer and test evidence")
        if not any(sources[0]["path"].startswith(p) for p in spec["source_prefixes"]):
            raise ValueError("contract primary source must remain in repository discovery scope")
    return cases


def selection_identity(case, snapshot):
    """No question/id/ref churn; include all selected dependency blobs."""
    return [
        [source["path"], snapshot["blobs"][source["path"]],
         source["definition"], source["max_lines"]]
        for source in case["sources"]
    ]


def case_question(case):
    selections = "\n".join(
        f"{s['role']}: {s['path']} :: {s['definition']}" for s in case["sources"]
    )
    return (
        case["question"] + "\nReviewed investigation selections:\n" + selections
        + "\nRole labels are owner retrieval intentions, not proof of runtime binding, "
        "supported reachability or a defect. These are partial source observations, "
        "not executed tests. Check excerpt completeness, actual caller/backend "
        "admission and existing implementation before a hypothesis. Request one "
        "decisive missing observation or abstain; no unsupported-state bug claims."
    )
