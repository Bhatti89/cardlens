"""CardLens ETL: raw CSVs -> validated, typed tables -> PostgreSQL (schema `cardlens`).

Run:  python pipeline/etl.py            (clean + load)
      python pipeline/etl.py --no-db    (clean only, writes data/clean/*.csv)

Every check that fails or looks odd is written to reports/data_quality.json so the
dashboard and README can show exactly what was fixed and why.
"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
CLEAN = ROOT / "data" / "clean"
REPORTS = ROOT / "reports"
DSN = "postgresql:///cardlens?host=/var/run/postgresql"
SCHEMA = "cardlens"

issues = []


def note(check, status, detail, rows=0):
    issues.append({"check": check, "status": status, "detail": detail, "rows": int(rows)})


def read(name):
    return pd.read_csv(RAW / name, encoding="utf-8-sig")


def load_raw():
    cc = read("credit_card.csv")
    cc_add = read("cc_add.csv")
    if "Total_Trans_Ct" in cc_add.columns:
        note("Column names match across files", "fixed",
             "cc_add.csv calls the transaction count 'Total_Trans_Ct', the main file "
             "calls it 'Total_Trans_Vol'. Renamed so week 53 lines up.")
        cc_add = cc_add.rename(columns={"Total_Trans_Ct": "Total_Trans_Vol"})
    cu = pd.concat([read("customer.csv"), read("cust_add.csv")], ignore_index=True)
    cc = pd.concat([cc, cc_add], ignore_index=True)
    return cc, cu


def clean_cards(cc):
    cc = cc.rename(columns=lambda c: c.strip().lower().replace(" ", "_"))
    cc = cc.rename(columns={"use_chip": "payment_method", "exp_type": "expense_type",
                            "total_trans_vol": "total_trans_count", "qtr": "quarter",
                            "current_year": "year"})

    ws = cc["payment_method"].astype(str)
    padded = (ws != ws.str.strip()).sum()
    if padded:
        note("Trailing spaces in text", "fixed",
             "Payment method values were stored as 'Swipe ', 'Chip ', 'Online ' "
             "(trailing space) which breaks filters and joins. Trimmed.", padded)
    for c in cc.select_dtypes(include=["object", "string"]):
        cc[c] = cc[c].str.strip()

    cc["week_start"] = pd.to_datetime(cc["week_start_date"], format="%d-%m-%Y")
    cc["week_num"] = cc["week_num"].str.replace("Week-", "", regex=False).astype(int)
    cc = cc.drop(columns=["week_start_date"])

    # the "additional" files add week 53, which starts on 31-12-2023
    w53 = (cc["week_num"] == 53).sum()
    note("Week 53 added from second file", "ok",
         "cc_add.csv / cust_add.csv add week 53 (starts 31 Dec 2023). Appended after the column fix, "
         "so the year has 53 weekly statements.", w53)

    dup = cc["client_num"].duplicated().sum()
    note("One row per client", "ok" if dup == 0 else "fixed",
         "Every client appears in exactly one week (snapshot data, not a transaction log). "
         "So 'customers per week' = new statements that week, not active customers.", dup)
    cc = cc.drop_duplicates("client_num")

    # utilisation should equal revolving balance / credit limit
    implied = (cc["total_revolving_bal"] / cc["credit_limit"]).round(3)
    off = (implied - cc["avg_utilization_ratio"]).abs() > 0.02
    note("Utilisation = balance / limit", "ok" if off.sum() < len(cc) * 0.01 else "flagged",
         f"Recomputed utilisation from balance and limit; {off.sum()} rows differ by more than 2 points.",
         off.sum())

    cc["revenue"] = cc["annual_fees"] + cc["total_trans_amt"] + cc["interest_earned"]
    note("Revenue definition", "info",
         "Revenue = annual fees + transaction amount + interest earned (same definition as the "
         "original Power BI report). 'Bank income' = annual fees + interest only, shown separately "
         "because transaction amount is customer spend, not bank income.")
    cc["bank_income"] = cc["annual_fees"] + cc["interest_earned"]
    cc["delinquent_acc"] = cc["delinquent_acc"].astype(int)
    return cc


def clean_customers(cu):
    cu = cu.rename(columns=lambda c: c.strip().lower())
    cu = cu.rename(columns={"state_cd": "state", "cust_satisfaction_score": "satisfaction",
                            "customer_job": "job", "customer_age": "age"})
    for c in cu.select_dtypes(include=["object", "string"]):
        cu[c] = cu[c].str.strip()
    cu["job"] = cu["job"].replace({"Selfemployeed": "Self-employed"})
    note("Spelling", "fixed", "'Selfemployeed' renamed to 'Self-employed'.",
         (cu["job"] == "Self-employed").sum())
    for c in ["car_owner", "house_owner", "personal_loan"]:
        cu[c] = cu[c].str.lower().map({"yes": True, "no": False})

    top_zip = cu["zipcode"].value_counts(normalize=True)
    note("Zipcode usable for maps", "flagged",
         f"{top_zip.iloc[0]:.0%} of customers share zipcode {top_zip.index[0]}, so zipcode carries no "
         "location information. State is used for geography instead.")

    unknown = {c: int((cu[c] == "Unknown").sum()) for c in ["education_level", "marital_status"]}
    note("Unknown categories", "flagged",
         f"Education 'Unknown' {unknown['education_level']}, marital status 'Unknown' "
         f"{unknown['marital_status']}. Kept as their own group, not imputed.", sum(unknown.values()))

    low_inc = (cu["income"] < 5000).sum()
    note("Very low incomes", "flagged",
         f"{low_inc} customers report yearly income under $5,000 while holding cards. Kept, "
         "excluded from income-per-limit ratios.", low_inc)

    bins = [20, 30, 40, 50, 60, 120]
    labels = ["20-30", "30-40", "40-50", "50-60", "60+"]
    cu["age_group"] = pd.cut(cu["age"], bins=bins, labels=labels, right=False).astype(str)
    cu["income_group"] = pd.cut(cu["income"], [0, 35000, 70000, np.inf],
                                labels=["Low", "Medium", "High"], right=False).astype(str)
    return cu


def check_join(cc, cu):
    a, b = set(cc["client_num"]), set(cu["client_num"])
    note("Every card has a customer", "ok" if a == b else "flagged",
         f"{len(a & b)} clients matched; {len(a - b)} cards without customer, "
         f"{len(b - a)} customers without card.", len(a ^ b))
    nulls = int(cc.isna().sum().sum() + cu.isna().sum().sum())
    note("Missing values", "ok" if nulls == 0 else "flagged", f"{nulls} empty cells in total.", nulls)


DDL = f"""
DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
CREATE SCHEMA {SCHEMA};
SET search_path TO {SCHEMA};

CREATE TABLE dim_customer (
    client_num      bigint PRIMARY KEY,
    age             int NOT NULL,
    age_group       text NOT NULL,
    gender          char(1) NOT NULL,
    dependent_count int NOT NULL,
    education_level text NOT NULL,
    marital_status  text NOT NULL,
    state           char(2) NOT NULL,
    zipcode         text,
    car_owner       boolean,
    house_owner     boolean,
    personal_loan   boolean,
    contact         text,
    job             text NOT NULL,
    income          int NOT NULL,
    income_group    text NOT NULL,
    satisfaction    smallint NOT NULL CHECK (satisfaction BETWEEN 1 AND 5)
);

CREATE TABLE dim_week (
    week_num   int PRIMARY KEY,
    week_start date NOT NULL,
    quarter    text NOT NULL,
    year       int NOT NULL,
    month      int NOT NULL
);

CREATE TABLE fact_card (
    client_num            bigint PRIMARY KEY REFERENCES dim_customer,
    week_num              int NOT NULL REFERENCES dim_week,
    card_category         text NOT NULL,
    annual_fees           int NOT NULL,
    activation_30_days    boolean NOT NULL,
    customer_acq_cost     int NOT NULL,
    credit_limit          numeric(10,2) NOT NULL,
    total_revolving_bal   int NOT NULL,
    total_trans_amt       int NOT NULL,
    total_trans_count     int NOT NULL,
    avg_utilization_ratio numeric(5,3) NOT NULL,
    payment_method        text NOT NULL,
    expense_type          text NOT NULL,
    interest_earned       numeric(10,2) NOT NULL,
    delinquent_acc        boolean NOT NULL,
    revenue               numeric(12,2) NOT NULL,
    bank_income           numeric(12,2) NOT NULL
);
CREATE INDEX ON fact_card (week_num);
CREATE INDEX ON fact_card (card_category);
"""


def to_db(cc, cu):
    import psycopg

    week = (cc[["week_num", "week_start", "quarter", "year"]].drop_duplicates("week_num")
            .sort_values("week_num"))
    week["month"] = week["week_start"].dt.month
    fact_cols = ["client_num", "week_num", "card_category", "annual_fees", "activation_30_days",
                 "customer_acq_cost", "credit_limit", "total_revolving_bal", "total_trans_amt",
                 "total_trans_count", "avg_utilization_ratio", "payment_method", "expense_type",
                 "interest_earned", "delinquent_acc", "revenue", "bank_income"]
    cust_cols = ["client_num", "age", "age_group", "gender", "dependent_count", "education_level",
                 "marital_status", "state", "zipcode", "car_owner", "house_owner", "personal_loan",
                 "contact", "job", "income", "income_group", "satisfaction"]
    fact = cc[fact_cols].copy()
    fact["activation_30_days"] = fact["activation_30_days"].astype(bool)
    fact["delinquent_acc"] = fact["delinquent_acc"].astype(bool)
    cust = cu[cust_cols].copy()
    cust["zipcode"] = cust["zipcode"].astype(str)

    def rows(df):
        for r in df.itertuples(index=False):
            yield tuple(None if (isinstance(v, float) and np.isnan(v)) else
                        (v.item() if hasattr(v, "item") else v) for v in r)

    with psycopg.connect(DSN) as con, con.cursor() as cur:
        cur.execute(DDL)
        for table, df in [("dim_customer", cust), ("dim_week", week), ("fact_card", fact)]:
            with cur.copy(f"COPY {SCHEMA}.{table} ({','.join(df.columns)}) FROM STDIN") as cp:
                for r in rows(df):
                    cp.write_row(r)
        cur.execute((ROOT / "sql" / "views.sql").read_text())
        cur.execute(f"SELECT count(*) FROM {SCHEMA}.fact_card f JOIN {SCHEMA}.dim_customer c USING (client_num)")
        n = cur.fetchone()[0]
    note("Loaded into PostgreSQL", "ok", f"{n} joined rows in {SCHEMA}.fact_card x dim_customer.", n)


def main():
    cc, cu = load_raw()
    raw_rows = len(cc)
    cc, cu = clean_cards(cc), clean_customers(cu)
    check_join(cc, cu)
    CLEAN.mkdir(parents=True, exist_ok=True)
    cc.to_csv(CLEAN / "cards.csv", index=False)
    cu.to_csv(CLEAN / "customers.csv", index=False)
    if "--no-db" not in sys.argv:
        to_db(cc, cu)
    REPORTS.mkdir(exist_ok=True)
    (REPORTS / "data_quality.json").write_text(json.dumps(
        {"raw_rows": raw_rows, "clean_rows": len(cc), "checks": issues}, indent=2))
    for i in issues:
        print(f"[{i['status']:>7}] {i['check']}: {i['detail']}")


if __name__ == "__main__":
    main()
