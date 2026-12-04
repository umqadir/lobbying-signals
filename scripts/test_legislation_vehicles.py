"""Regression tests for recurring-legislation vehicles (08_trends.py,
rules/legislation_vehicles.json).

Covers:
  - the mapping file's shape (known vehicles, no duplicate bills, fiscal
    year within the bill's Congress)
  - House / Senate numbers and named forms of one vehicle collapsing
  - unmapped identities passing through unchanged
  - a renumbered bill no longer reading as a year-over-year move

Run: python scripts/test_legislation_vehicles.py
"""

import importlib.util
import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # so 08_trends.py can `from db import ...`

spec = importlib.util.spec_from_file_location("trends", ROOT / "08_trends.py")
trends = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trends)
vehicle = trends.legislation_vehicle

NDAA = "National Defense Authorization Act (annual)"
DEFENSE = "Defense appropriations (annual)"
THUD = "Transportation-HUD appropriations (annual)"
CR = "Continuing resolutions (annual)"
PACKAGES = "Omnibus and minibus appropriations (annual)"
INTEL = "Intelligence Authorization Act (annual)"

# (normalized identity, expected vehicle; None = unchanged)
CASES = [
    # FY2027 NDAA: House and Senate numbers, FY-prefixed and bare names
    ("H.R. 8800 (119th Congress)", NDAA),
    ("S. 4784 (119th Congress)", NDAA),
    ("FY2027 National Defense Authorization Act", NDAA),
    ("National Defense Authorization Act for Fiscal Year 2027", NDAA),
    ("Senate FY2027 National Defense Authorization Act", NDAA),
    ("National Defense Authorization Act", NDAA),
    # FY2026 NDAA, including the enacted Senate vehicle and the House
    # SPEED Act / NDAA bill
    ("S. 2296 (119th Congress)", NDAA),
    ("S. 1071 (119th Congress)", NDAA),
    ("H.R. 3838 (119th Congress)", NDAA),
    ("FY2026 National Defense Authorization Act", NDAA),
    ("Inhofe National Defense Authorization Act", NDAA),
    # Regular appropriations bills, both fiscal years
    ("H.R. 4016 (119th Congress)", DEFENSE),
    ("S. 2572 (119th Congress)", DEFENSE),
    ("H.R. 9495 (119th Congress)", DEFENSE),
    ("FY2027 Defense Appropriations Act", DEFENSE),
    ("Department of Defense Appropriations Act, 2026", DEFENSE),
    ("H.R. 4552 (119th Congress)", THUD),
    ("H.R. 9170 (119th Congress)", THUD),
    ("Urban Development Appropriations Act", THUD),
    # Stopgaps, packages, intelligence authorization
    ("H.R. 1968 (119th Congress)", CR),
    ("H.R. 6500 (119th Congress)", CR),
    ("Full-Year Continuing Appropriations and Extensions Act, 2025", CR),
    ("H.R. 7148 (119th Congress)", PACKAGES),
    ("Consolidated Appropriations Act, 2021", PACKAGES),
    ("S. 2342 (119th Congress)", INTEL),
    ("FY2027 Intelligence Authorization Act", INTEL),
    # Number reused as a later vehicle keys to the bill most mentions cite
    ("H.R. 4373 (117th Congress)", "State-Foreign Operations appropriations (annual)"),
    # Unmapped identities are unchanged: same number in another Congress,
    # non-recurring bills, statutes whose names overlap vehicle words
    ("H.R. 8800 (118th Congress)", None),
    ("H.R. 6644 (119th Congress)", None),
    ("Water Resources Development Act of 2026", None),
    ("One Big Beautiful Bill Act", None),
    ("Defense Production Act", None),
    ("Homeland Security Act", None),
    ("Economic Recovery Omnibus Emergency Solutions Act", None),
    ("Relief Supplemental Appropriations Act", None),
    ("FY2026 Appropriations Act", None),
]


def check_file(failures: list) -> int:
    data = json.loads(trends.VEHICLES_PATH.read_text(encoding="utf-8"))
    vehicles = data["vehicles"]
    labels = [v["label"] for v in vehicles.values()]
    if len(set(labels)) != len(labels):
        failures.append(("labels", "unique", labels))
    prefixes = set(trends.BILL_TYPES.values())
    seen = set()
    for row in data["bills"]:
        bill, congress, fiscal_year, vid = row[:4]
        first_year = 1789 + 2 * (congress - 1)
        if not (4 <= len(row) <= 5 and vid in vehicles
                and re.fullmatch(r"(\S+) [1-9]\d*", bill) and bill.split()[0] in prefixes
                and first_year <= fiscal_year <= first_year + 2
                and (bill, congress) not in seen):
            failures.append(("bill row", "valid, unique", row))
        seen.add((bill, congress))
    for v in vehicles.values():
        for pattern in v["names"]:
            re.compile(pattern)
    return len(data["bills"])


def main() -> int:
    failures = []
    bills = check_file(failures)

    for identity, expected in CASES:
        got = vehicle(identity)
        want = identity if expected is None else expected
        status = "ok  " if got == want else "FAIL"
        if got != want:
            failures.append((identity, want, got))
        print(f"  {status}  {identity[:60]:62s} -> {got!r}")

    # One activity citing both chambers' numbers and the name counts once.
    got = trends.group_vehicles(["H.R. 8800 (119th Congress)", "S. 4784 (119th Congress)",
                                 "FY2027 National Defense Authorization Act",
                                 "H.R. 6644 (119th Congress)", "", "H.R. 6644 (119th Congress)"])
    if got != [NDAA, "H.R. 6644 (119th Congress)"]:
        failures.append(("group_vehicles", [NDAA, "H.R. 6644 (119th Congress)"], got))

    # Renumbering: last year's FY2026 bills against this year's FY2027 bills.
    # By number the expiring bill is a high-confidence collapse; grouped, the
    # vehicle compares like with like and the new bill is no new entry.
    baseline_acts = [["S. 2296 (119th Congress)"]] * 900 + [["H.R. 4016 (119th Congress)"]] * 870
    current_acts = ([["S. 2296 (119th Congress)"]] * 95 + [["H.R. 8800 (119th Congress)", "S. 4784 (119th Congress)"]] * 850
                    + [["H.R. 4016 (119th Congress)"]] * 60 + [["H.R. 9495 (119th Congress)"]] * 830)

    def leg(acts, group):
        counts = Counter(i for a in acts for i in (trends.group_vehicles(a) if group else a))
        return {'legislation': counts, 'total_rows': 45000}

    by_number, _ = trends.calc_change(leg(current_acts, False), leg(baseline_acts, False), 'legislation')
    grouped, _ = trends.calc_change(leg(current_acts, True), leg(baseline_acts, True), 'legislation')
    by_name = {r['name']: r for r in by_number}
    if by_name["S. 2296 (119th Congress)"]['confidence'] != 'high' or by_name["H.R. 8800 (119th Congress)"]['baseline_count']:
        failures.append(("by-number fixture", "expiring bill high, new bill from zero", by_name))
    rows = {r['name']: (r['baseline_count'], r['count']) for r in grouped}
    if rows != {NDAA: (900, 945), DEFENSE: (870, 890)}:
        failures.append(("grouped YoY", {NDAA: (900, 945), DEFENSE: (870, 890)}, rows))
    alerts = trends.generate_alerts({'legislation': {'quarter': grouped}})
    if any(a['signal_confidence'] == 'high' for a in alerts):
        failures.append(("grouped alerts", "no high-confidence alert", alerts))

    print()
    if failures:
        print(f"{len(failures)} FAILURE(S):")
        for name, exp, got in failures:
            print(f"  {name!r}: expected {exp!r}, got {got!r}")
        return 1
    print(f"All {len(CASES)} vehicle cases passed; {bills} mapped bills valid; "
          "activity dedupe, grouped year-over-year comparison and alerts passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
