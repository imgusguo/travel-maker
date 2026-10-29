"""Validate P0 reference contracts and documents; never exercise the product or providers."""
from __future__ import annotations

import copy
import hashlib
import json
import re
import sys
import unicodedata
from datetime import date, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from urllib.parse import unquote

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[2]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def digest(value) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def heading_slug(text: str) -> str:
    text = text.lower().replace("`", "")
    return "".join(c for c in text if unicodedata.category(c)[0] in "LNM"
                   or c.isspace() or c in "_-").replace(" ", "-")


def patch_value(base, changes):
    value = copy.deepcopy(base)
    for change in changes:
        require(change["op"] == "replace", "fixture patch must be replace")
        tokens = [p.replace("~1", "/").replace("~0", "~")
                  for p in change["path"].split("/")[1:]]
        target = value
        for token in tokens[:-1]:
            target = target[int(token)] if isinstance(target, list) else target[token]
        key = int(tokens[-1]) if isinstance(target, list) else tokens[-1]
        require((isinstance(target, list) and 0 <= key < len(target))
                or (isinstance(target, dict) and key in target), "invalid fixture patch")
        target[key] = copy.deepcopy(change["value"])
    return value


def validate_documents():
    paths = [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]
    docs = {p.resolve(): p.read_text(encoding="utf-8") for p in paths}
    checked_links = 0
    for path, text in docs.items():
        fenced = False
        columns = None
        for number, line in enumerate(text.splitlines(), 1):
            if line.startswith("```"):
                fenced = not fenced
                columns = None
                continue
            if fenced:
                continue
            require(not line.endswith((" ", "\t")), f"{path}:{number}: trailing space")
            require("\ufffd" not in line, f"{path}:{number}: replacement character")
            if line.startswith("|"):
                count = len(line.split("|"))
                require(columns is None or columns == count,
                        f"{path}:{number}: inconsistent table")
                columns = count
            else:
                columns = None
            for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", line):
                if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target):
                    continue
                dest, _, anchor = target.partition("#")
                resolved = (path.parent / unquote(dest)).resolve() if dest else path
                require(resolved.is_file(), f"{path}:{number}: missing {target}")
                if anchor:
                    require(resolved in docs, f"anchor target is not markdown: {target}")
                    headings = [heading_slug(m.group(1)) for m in
                                re.finditer(r"^#{1,6} (.+)$", docs[resolved], re.M)]
                    require(unquote(anchor) in headings,
                            f"{path}:{number}: missing anchor {target}")
                checked_links += 1
        require(not fenced, f"{path}: unclosed fence")
    return len(paths), checked_links


def main():
    catalog = load_json(ROOT / "contracts/p0.schema.json")
    fixture = load_json(ROOT / "contracts/fixtures/p0-cases.json")
    Draft202012Validator.check_schema(catalog)
    checker = FormatChecker()
    examples = fixture["examples"]
    by_id = {x["id"]: x for x in examples}
    require(len(by_id) == len(examples), "duplicate example id")
    valid_count = 0
    invalid_count = 0
    for example in examples:
        require(example["schema"] in catalog["$defs"], "unknown definition")
        schema = {**catalog, "$ref": "#/$defs/" + example["schema"]}
        errors = list(Draft202012Validator(schema, format_checker=checker)
                      .iter_errors(example["value"]))
        if example["valid"]:
            require(not errors, f"{example['id']}: " + "; ".join(e.message for e in errors))
            valid_count += 1
        else:
            require(errors, f"{example['id']}: invalid example accepted")
            require(any(e.validator == example["expected_error_keyword"] for e in errors),
                    f"{example['id']}: wrong rejection: {[e.validator for e in errors]}")
            invalid_count += 1

    scenarios = fixture["scenarios"]
    require([x["case_id"] for x in scenarios] ==
            [f"P0-C{i:02d}" for i in range(1, len(scenarios) + 1)], "case IDs")
    for case in scenarios:
        require(case["execution_status"] == "NOT_RUN", "business acceptance is not executed")
        require(case["input_ref"] in by_id, "unknown scenario input")
        patched = patch_value(by_id[case["input_ref"]]["value"], case["changes"])
        schema = {**catalog, "$ref": "#/$defs/" + by_id[case["input_ref"]]["schema"]}
        Draft202012Validator(schema, format_checker=checker).validate(patched)
        # A shape-valid scenario is NOT an implementation or business-rule test.

    trip = by_id["itinerary"]["value"]
    req = trip["requirements"]
    start = date.fromisoformat(req["start_date"])
    require(start.weekday() == 0, "fixed baseline date must be Monday")
    require(len(trip["days"]) == req["days"] == 3, "baseline day count")
    require(req["party"]["seniors"] <= req["party"]["adults"], "baseline party")
    require(datetime.fromisoformat(req["arrival_at"]) <
            datetime.fromisoformat(req["departure_at"]), "baseline travel window")
    known = estimated = unknown = 0
    all_stops = set()
    evidence_ids = {x["value"]["evidence_id"] for x in examples if x["schema"] == "Evidence"}
    for index, day in enumerate(trip["days"], 1):
        require(day["day_index"] == index, "baseline day index")
        require(date.fromisoformat(day["date"]) == start + timedelta(days=index - 1),
                "baseline date sequence")
        stops = day["stops"]
        for stop in stops:
            require(stop["stop_id"] not in all_stops, "duplicate baseline stop")
            all_stops.add(stop["stop_id"])
            require(datetime.fromisoformat(stop["start_at"]) <
                    datetime.fromisoformat(stop["end_at"]), "baseline stop time")
            require(set(stop["evidence_ids"] + stop["recommendation_evidence_ids"])
                    <= evidence_ids, "baseline stop evidence")
        require(len(day["route_legs"]) == len(stops) - 1, "baseline route count")
        for j, leg in enumerate(day["route_legs"]):
            require(leg["from_stop_id"] == stops[j]["stop_id"] and
                    leg["to_stop_id"] == stops[j+1]["stop_id"], "baseline route pairing")
            require(set(leg["evidence_ids"]) <= evidence_ids, "baseline route evidence")
        day_costs = [c for s in stops for c in s["costs"]] + [
            c for leg in day["route_legs"] for c in leg["costs"]]
        for cost in day_costs:
            if cost["category"] not in req["budget"]["included_categories"]:
                continue
            if cost["status"] == "KNOWN":
                known += cost["amount_minor"]
            elif cost["status"] == "ESTIMATED":
                estimated += cost["amount_minor"]
            else:
                unknown += 1
        if "meals" in req["budget"]["included_categories"] and not any(
                c["category"] == "meals" for c in day_costs):
            unknown += 1  # One explicitly missing meal allowance per fixture day.
    summary = trip["cost_summary"]
    require((known, estimated, unknown) ==
            (summary["known_minor"], summary["estimated_minor"], summary["unknown_item_count"]),
            "baseline cost summary")
    require(estimated == 39000 and unknown == 3, "baseline expected arithmetic")
    require(by_id["verification_report"]["value"]["cost_summary"] == summary,
            "baseline report summary")
    require(all(x["value"]["data_origin"] == "FIXTURE" for x in examples
                if x["schema"] == "Evidence"), "fixture must not claim real sources")

    proposal = by_id["proposal"]["value"]
    payload = {"schema_version": fixture["contract_version"], **{
        k: proposal[k] for k in ("trip_id", "base_revision", "itinerary",
                                "verification_report", "impact_days", "expires_at")}}
    require(digest(payload) == proposal["content_hash"], "proposal content hash")
    require(by_id["confirm_proposal"]["value"]["content_hash"] == proposal["content_hash"],
            "confirmation hash reference")

    markdown_count, links = validate_documents()
    board = (ROOT / "docs/05-开发里程碑与进度追踪.md").read_text(encoding="utf-8")
    rows = [[cell.strip() for cell in line.split("|")[1:-1]]
            for line in board.splitlines() if re.match(r"^\| (P[0-3]-\d{2}|CLOUD-\d{2}) \|", line)]
    core = [r for r in rows if not r[0].startswith("CLOUD-") and r[0] != "P3-02"]
    optional = [r for r in rows if r not in core]
    require(len(core) == 23 and len(optional) == 3, "board node count")
    allowed_statuses = {"未开始", "进行中", "待验收", "已验收", "阻塞", "待排期"}
    require(all(len(r) == 6 and r[4] in allowed_statuses for r in rows), "board statuses")
    require(next(r for r in core if r[0] == "P0-00")[4] == "已验收", "P0-00 status")
    accepted = [r for r in core if r[4] == "已验收"]
    require(all(r[5] != "—" for r in accepted), "accepted node needs evidence")
    require(f"{len(accepted)}/23" in board, "board progress count")
    result = {
        "scope": "P0-00 contract/document checks only",
        "python": sys.version.split()[0],
        "jsonschema": version("jsonschema"),
        "definitions": len(catalog["$defs"]),
        "valid_examples": valid_count,
        "invalid_examples_rejected": invalid_count,
        "future_scenarios_not_run": len(scenarios),
        "markdown_files": markdown_count,
        "local_links": links,
        "baseline_estimated_minor": estimated,
        "baseline_unknown_cost_items": unknown,
        "proposal_content_hash": proposal["content_hash"],
        "accepted_spec_nodes": 1,
        "accepted_core_nodes": len(accepted),
        "core_nodes": len(core),
        "optional_nodes": len(optional),
        "product_tests_executed": 0,
        "provider_calls": 0,
        "result": "PASS",
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
