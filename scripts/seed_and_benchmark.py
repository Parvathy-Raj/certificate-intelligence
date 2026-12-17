"""Bonus: insert N dummy certificates, then time the searches the UI runs.

    python -m scripts.seed_and_benchmark              # seed 100,000 (if not already) + benchmark
    python -m scripts.seed_and_benchmark --bench-only
    python -m scripts.seed_and_benchmark --clear      # remove generated rows

Generated rows have notes = 'GENERATED' so they can be removed without touching real ones.
"""
from __future__ import annotations

import argparse
import random
import statistics
import sys
import time
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from faker import Faker  # noqa: E402

from app import db  # noqa: E402
from app.services import repository as repo  # noqa: E402
from app.services.extractor import PREFERRED_TYPES  # noqa: E402

MARKER = "GENERATED"
AUTHORITIES = ["Nova Maritime Authority", "Bluewater Maritime Academy", "Harbour Point Safety Institute",
               "Oceanlink Radio College", "Harbourview Medical Clinic", "Atlantic Survey Bureau"]
PERSON_TYPES, SHIP_TYPES = PREFERRED_TYPES[:14], PREFERRED_TYPES[14:]
SHIP_PREFIX = ["MV", "MT", "SS", "MSC", "LNG"]


def seed(conn, count: int) -> None:
    fake = Faker()
    Faker.seed(42)
    rnd = random.Random(42)
    today = date.today()
    rows = []
    for i in range(count):
        is_ship = rnd.random() < 0.15
        ctype = rnd.choice(SHIP_TYPES if is_ship else PERSON_TYPES)
        authority = rnd.choice(AUTHORITIES)
        issue = today - timedelta(days=rnd.randint(0, 3650))
        expiry = None if rnd.random() < 0.05 else issue + timedelta(days=rnd.randint(365, 1825))
        name = f"{rnd.choice(SHIP_PREFIX)} {fake.last_name()} {fake.word().title()}" if is_ship else fake.name()
        number = f"{''.join(w[0] for w in authority.split())}-{ctype[:3].upper()}-{issue.year}-{i:06d}"
        rows.append((
            ctype, "Ship" if is_ship else "Person", None if is_ship else name, name if is_ship else None, name,
            number, repo.normalize_number(number), authority, repo.normalize_authority(authority),
            issue.isoformat(), expiry.isoformat() if expiry else None, 0.95, MARKER,
        ))
    started = time.perf_counter()
    with db.transaction(conn):
        conn.executemany(
            """INSERT OR IGNORE INTO certificates (certificate_type, subject_type, holder_name, ship_name, subject_name,
                   certificate_number, certificate_number_norm, issuing_authority, issuing_authority_norm,
                   issue_date, expiry_date, confidence, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
    conn.execute("ANALYZE")  # give the query planner fresh statistics
    print(f"Inserted {count:,} rows in {time.perf_counter() - started:.1f}s")


def bench(conn) -> None:
    total = conn.execute("SELECT COUNT(*) FROM certificates").fetchone()[0]
    print(f"\nBenchmark on {total:,} certificates (median of 5 runs, page of 25 + total count)\n")
    soon = date.today() + timedelta(days=30)
    cases = {
        "Default list, sorted by expiry": repo.SearchParams(),
        "Name partial match 'smit'": repo.SearchParams(q="smit"),
        "Certificate no. partial '00417'": repo.SearchParams(q="00417"),
        "Status = Expiring": repo.SearchParams(status="Expiring"),
        "Status = Expired, newest first": repo.SearchParams(status="Expired", order="desc"),
        "Expiring in next 30 days": repo.SearchParams(expiry_from=date.today(), expiry_to=soon),
        "Type + status + name": repo.SearchParams(q="john", status="Valid", certificate_type="Medical Fitness"),
        "Sort by name, page 2,000": repo.SearchParams(sort="subject_name", page=2000),
    }
    for label, params in cases.items():
        times, result = [], None
        for _ in range(5):
            t = time.perf_counter()
            result = repo.search_certificates(conn, params)
            times.append((time.perf_counter() - t) * 1000)
        print(f"  {label:<36} {statistics.median(times):7.1f} ms   {result['total']:>7,} matches")

    print("\nQuery plans (proof the indexes are used):")
    for label, params in [("expiry sort", repo.SearchParams()),
                          ("name search", repo.SearchParams(q="smit")),
                          ("status filter", repo.SearchParams(status="Expiring"))]:
        where, args = repo.build_where(params, date.today())
        plan = conn.execute(
            f"EXPLAIN QUERY PLAN SELECT c.id FROM certificates c{where} ORDER BY c.expiry_date LIMIT 25", args
        ).fetchall()
        print(f"  {label}: " + " | ".join(r["detail"] for r in plan))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=100_000)
    ap.add_argument("--bench-only", action="store_true")
    ap.add_argument("--clear", action="store_true")
    args = ap.parse_args()
    db.init_db()
    with db.get_conn() as conn:
        if args.clear:
            with db.transaction(conn):
                n = conn.execute("DELETE FROM certificates WHERE notes = ?", (MARKER,)).rowcount
            print(f"Removed {n:,} generated rows")
            return
        existing = conn.execute("SELECT COUNT(*) FROM certificates WHERE notes = ?", (MARKER,)).fetchone()[0]
        if not args.bench_only:
            if existing:
                print(f"{existing:,} generated rows already present; skipping seed (use --clear first to re-seed)")
            else:
                seed(conn, args.count)
        bench(conn)


if __name__ == "__main__":
    main()
