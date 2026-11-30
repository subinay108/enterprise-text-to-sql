"""
Create data/enterprise.db: the mock "business" database users query.

    uv run python scripts/seed_enterprise_db.py            # 300 employees
    uv run python scripts/seed_enterprise_db.py --rows 500

The data is generated from a fixed random seed, so every run produces the
same database (useful for repeatable tests and demos). The file is
recreated from scratch each time.
"""

import argparse
import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_PATH = BASE_DIR / "data" / "enterprise.db"

SCHEMA = """
CREATE TABLE employees (
    employee_id   INTEGER PRIMARY KEY,
    first_name    TEXT    NOT NULL,
    last_name     TEXT    NOT NULL,
    email         TEXT    NOT NULL UNIQUE,
    department    TEXT    NOT NULL,
    job_title     TEXT    NOT NULL,
    hire_date     DATE    NOT NULL,
    salary        NUMERIC(10, 2) NOT NULL,
    city          TEXT    NOT NULL,
    country       TEXT    NOT NULL,
    is_active     BOOLEAN NOT NULL DEFAULT 1,
    manager_id    INTEGER REFERENCES employees(employee_id)
);

CREATE INDEX ix_employees_department ON employees(department);
CREATE INDEX ix_employees_manager_id ON employees(manager_id);
"""

FIRST_NAMES = [
    "James", "Mary", "Robert", "Patricia", "John", "Jennifer", "Michael",
    "Linda", "David", "Elizabeth", "William", "Barbara", "Richard", "Susan",
    "Joseph", "Jessica", "Thomas", "Sarah", "Charles", "Karen", "Priya",
    "Arjun", "Wei", "Mei", "Hiroshi", "Yuki", "Carlos", "Sofia", "Ahmed",
    "Fatima", "Lukas", "Emma", "Olga", "Ivan", "Aisha", "Kwame", "Noah",
    "Chloe", "Mateo", "Isabella",
]

LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller",
    "Davis", "Rodriguez", "Martinez", "Hernandez", "Lopez", "Wilson",
    "Anderson", "Thomas", "Taylor", "Moore", "Jackson", "Martin", "Lee",
    "Sharma", "Patel", "Nair", "Chen", "Wang", "Tanaka", "Sato", "Silva",
    "Khan", "Müller", "Schmidt", "Ivanova", "Mensah", "Dubois", "Rossi",
]

# department -> [(job title, min salary, max salary)], index 0 = manager
DEPARTMENTS = {
    "Engineering": [
        ("Engineering Manager", 150_000, 210_000),
        ("Senior Software Engineer", 130_000, 180_000),
        ("Software Engineer", 90_000, 135_000),
        ("QA Engineer", 70_000, 105_000),
        ("DevOps Engineer", 100_000, 150_000),
    ],
    "Data": [
        ("Data Science Manager", 145_000, 200_000),
        ("Data Scientist", 105_000, 160_000),
        ("Data Engineer", 100_000, 150_000),
        ("Data Analyst", 70_000, 105_000),
    ],
    "Sales": [
        ("Sales Director", 130_000, 190_000),
        ("Account Executive", 65_000, 120_000),
        ("Sales Development Representative", 50_000, 75_000),
    ],
    "Marketing": [
        ("Marketing Manager", 110_000, 160_000),
        ("Content Strategist", 60_000, 95_000),
        ("Marketing Analyst", 60_000, 90_000),
    ],
    "Finance": [
        ("Finance Manager", 120_000, 170_000),
        ("Financial Analyst", 70_000, 110_000),
        ("Accountant", 60_000, 90_000),
    ],
    "Human Resources": [
        ("HR Manager", 100_000, 145_000),
        ("HR Business Partner", 70_000, 105_000),
        ("Recruiter", 55_000, 85_000),
    ],
    "Customer Support": [
        ("Support Manager", 85_000, 120_000),
        ("Support Specialist", 45_000, 70_000),
    ],
}

# Department sizes are uneven on purpose, so "which department is
# largest?" has a clear answer.
DEPARTMENT_WEIGHTS = {
    "Engineering": 30, "Data": 12, "Sales": 20, "Marketing": 10,
    "Finance": 8, "Human Resources": 6, "Customer Support": 14,
}

LOCATIONS = [
    ("New York", "United States"), ("San Francisco", "United States"),
    ("Austin", "United States"), ("Toronto", "Canada"),
    ("London", "United Kingdom"), ("Berlin", "Germany"),
    ("Bangalore", "India"), ("Singapore", "Singapore"),
    ("Sydney", "Australia"),
]

COMPANY_FOUNDED = date(2012, 1, 1)
DATA_AS_OF = date(2026, 6, 30)


def random_date(rng: random.Random, start: date, end: date) -> date:
    return start + timedelta(days=rng.randint(0, (end - start).days))


def generate_employees(rows: int, seed: int) -> list[tuple]:
    rng = random.Random(seed)
    used_emails: set[str] = set()
    employees: list[tuple] = []
    managers: dict[str, int] = {}

    # One manager per department first, so everyone else can report to one.
    # The first manager (Engineering) acts as the CEO-level root: managers
    # report to them, and they report to nobody.
    departments = list(DEPARTMENTS)
    plan = departments + rng.choices(
        departments,
        weights=[DEPARTMENT_WEIGHTS[d] for d in departments],
        k=max(0, rows - len(departments)),
    )

    for employee_id, department in enumerate(plan[:rows], start=1):
        is_manager = department not in managers
        titles = DEPARTMENTS[department]
        title, low, high = titles[0] if is_manager else rng.choice(titles[1:])

        first = rng.choice(FIRST_NAMES)
        last = rng.choice(LAST_NAMES)

        base_email = f"{first}.{last}".lower().replace("ü", "u")
        email = f"{base_email}@acme-corp.com"
        suffix = 2
        while email in used_emails:
            email = f"{base_email}{suffix}@acme-corp.com"
            suffix += 1
        used_emails.add(email)

        city, country = rng.choice(LOCATIONS)
        hire_date = random_date(rng, COMPANY_FOUNDED, DATA_AS_OF)
        salary = round(rng.uniform(low, high) / 500) * 500  # round to 500
        is_active = 1 if rng.random() > 0.08 else 0  # ~8% have left

        if is_manager:
            managers[department] = employee_id
            manager_id = None if employee_id == 1 else 1
        else:
            manager_id = managers[department]

        employees.append((
            employee_id, first, last, email, department, title,
            hire_date.isoformat(), salary, city, country, is_active,
            manager_id,
        ))

    return employees


def seed(path: Path, rows: int, seed_value: int) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)

    employees = generate_employees(rows, seed_value)

    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT INTO employees VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            employees,
        )

    return len(employees)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--rows", type=int, default=300)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--path", type=Path, default=DEFAULT_PATH)
    args = parser.parse_args()

    if args.rows < len(DEPARTMENTS):
        parser.error(f"--rows must be at least {len(DEPARTMENTS)}")

    count = seed(args.path, args.rows, args.seed)
    print(f"Created {args.path} with {count} employees")


if __name__ == "__main__":
    main()
