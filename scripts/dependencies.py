"""Measure unique resolved crates per release target; audit all locked versions."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request

from release import ROOT, TARGETS


def graph(target, edges):
    rows = subprocess.check_output([
        "cargo", "tree", "--locked", "--target", target, "--edges", edges,
        "--prefix", "none", "--format", "{p}", "--no-dedupe",
    ], cwd=ROOT, text=True).splitlines()
    # The application itself is not a dependency. Keep package versions.
    return {" ".join(row.split()[:2]) for row in rows if not row.startswith("herdr-wt v")}


def report(base=None):
    targets = {}
    for _, triple in TARGETS.values():
        production = graph(triple, "normal,build")
        with_tests = graph(triple, "normal,build,dev")
        targets[triple] = {"production": sorted(production), "dev_only": sorted(with_tests - production)}
    print("| Target | Production (incl. build) | Additional for tests |")
    print("| --- | ---: | ---: |")
    for triple, sets in targets.items():
        print(f"| `{triple}` | {len(sets['production'])} | {len(sets['dev_only'])} |")
    if base:
        previous = json.loads(base.read_text())
        for triple, sets in targets.items():
            for kind, current in sets.items():
                before = set(previous.get(triple, {}).get(kind, []))
                for label, change in [("added", set(current) - before), ("removed", before - set(current))]:
                    if change:
                        print(f"\n{triple} / {kind} {label}: " + ", ".join(sorted(change)))
    return targets


HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "herdr-wt-dependency-audit/1.0",
}


def query_osv(lock_path: Path) -> set[tuple[str, str, str]]:
    with lock_path.open("rb") as lock:
        packages = [
            p for p in tomllib.load(lock)["package"]
            if p.get("source", "").startswith("registry+")
        ]
    queries = [
        {"version": p["version"], "package": {"ecosystem": "crates.io", "name": p["name"]}}
        for p in packages
    ]
    url = "https://" + "api.osv.dev/v1/querybatch"
    req = urllib.request.Request(
        url,
        data=json.dumps({"queries": queries}).encode(),
        headers=HEADERS,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            results = json.load(response)["results"]
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")
        sys.exit(f"OSV querybatch failed ({exc.code}) for {req.full_url}: {body}")

    found = set()
    for package, result in zip(packages, results, strict=True):
        for vuln in result.get("vulns", []):
            found.add((package["name"], package["version"], vuln["id"]))
    return found


def describe_vuln(vuln_id: str) -> str:
    url = "https://" + f"api.osv.dev/v1/vulns/{vuln_id}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": HEADERS["User-Agent"]},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        return f"(failed to fetch details: HTTP {exc.code})"
    fixed = [
        event["fixed"]
        for affected in data.get("affected", [])
        for r in affected.get("ranges", [])
        for event in r.get("events", [])
        if "fixed" in event
    ]
    fix_str = f" (fixed in {', '.join(fixed)})" if fixed else " (no fix yet)"
    return f"{data.get('summary', '').strip()}{fix_str}"


def audit(base_lock: Path | None = None):
    current = query_osv(ROOT / "Cargo.lock")
    baseline = query_osv(base_lock) if base_lock else set()

    new_keys = current - baseline
    existing_keys = current & baseline
    fixed_keys = baseline - current

    for name, version, vuln_id in sorted(fixed_keys):
        print(f"RESOLVED: {name} {version}: {vuln_id}")

    for name, version, vuln_id in sorted(existing_keys):
        print(f"PRE-EXISTING (on base): {name} {version}: {vuln_id} — {describe_vuln(vuln_id)}")

    if new_keys:
        lines = [
            f"NEW: {name} {version}: {vuln_id} — {describe_vuln(vuln_id)}"
            for name, version, vuln_id in sorted(new_keys)
        ]
        sys.exit("\n".join(lines))

    print(f"Audit passed ({len(new_keys)} new, {len(existing_keys)} pre-existing, {len(fixed_keys)} resolved).")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", type=Path)
    parser.add_argument("--compare", type=Path)
    parser.add_argument("--audit", action="store_true")
    parser.add_argument("--base-lock", type=Path)
    args = parser.parse_args()
    if args.audit:
        audit(args.base_lock)
    else:
        sets = report(args.compare)
        if args.json:
            args.json.write_text(json.dumps(sets, indent=2) + "\n")
