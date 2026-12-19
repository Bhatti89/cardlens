"""CardLens analysis: statistics, segmentation, risk check and upgrade list.

Reads the clean tables from PostgreSQL (schema `cardlens`, view v_card) and writes
  reports/insights.json        everything the dashboard's Insights / Segments / Risk pages show
  dashboard/public/cards.json  compact column-wise data for the in-browser cross-filtering

Run after pipeline/etl.py:  python analysis/analyze.py
"""
import json
from pathlib import Path

import numpy as np
import pandas as pd
import psycopg
from scipy import stats
from sklearn.cluster import KMeans
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import silhouette_score
from sklearn.model_selection import StratifiedKFold, cross_val_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sklearn.compose import make_column_transformer

ROOT = Path(__file__).resolve().parents[1]
DSN = "postgresql:///cardlens?host=/var/run/postgresql"
SEED = 7


def load():
    with psycopg.connect(DSN) as con:
        cur = con.execute("SELECT * FROM cardlens.v_card ORDER BY client_num")
        cols = [d.name for d in cur.description]
        df = pd.DataFrame(cur.fetchall(), columns=cols)
    for c in df.columns:
        if df[c].dtype == object and isinstance(df[c].iloc[0], (int, float)) is False:
            try:
                df[c] = pd.to_numeric(df[c])
            except (ValueError, TypeError):
                pass
    return df


def r(x, n=4):
    return None if x is None or (isinstance(x, float) and np.isnan(x)) else round(float(x), n)


# ---------------------------------------------------------------- headline facts
def headline(df):
    tier = df.groupby("card_category")["revenue"].sum().sort_values(ascending=False)
    exp = df.groupby("expense_type")["total_trans_amt"].sum().sort_values(ascending=False)
    pay = df.groupby("payment_method")["total_trans_amt"].sum() / df["total_trans_amt"].sum()
    st = df.groupby("state")["revenue"].sum().sort_values(ascending=False)
    q = df.groupby("quarter")["revenue"].sum()
    return {
        "cards": len(df),
        "revenue": r(df["revenue"].sum(), 0),
        "bank_income": r(df["bank_income"].sum(), 0),
        "trans_amt": r(df["total_trans_amt"].sum(), 0),
        "interest": r(df["interest_earned"].sum(), 0),
        "activation_rate": r(df["activation_30_days"].mean()),
        "delinquency_rate": r(df["delinquent_acc"].mean()),
        "blue_revenue_share": r(tier.get("Blue", 0) / tier.sum()),
        "top_expense": exp.index[0], "top_expense_share": r(exp.iloc[0] / exp.sum()),
        "swipe_share": r(pay.get("Swipe", 0)), "online_share": r(pay.get("Online", 0)),
        "top5_state_share": r(st.head(5).sum() / st.sum()), "top_states": list(st.head(5).index),
        "best_quarter": q.idxmax(), "best_quarter_share": r(q.max() / q.sum()),
    }


# ---------------------------------------------------------------- what drives spend
def spend_drivers(df):
    y = np.log(df["total_trans_amt"])
    out = []
    for col in ["income", "credit_limit", "total_trans_count", "age", "avg_utilization_ratio",
                "dependent_count", "satisfaction", "customer_acq_cost"]:
        rho, p = stats.spearmanr(df[col], y)
        out.append({"feature": col, "spearman": r(rho, 3), "p": float(f"{p:.3g}")})
    out.sort(key=lambda d: -abs(d["spearman"]))
    # simple elasticity: log spend on log income
    lr = stats.linregress(np.log(df["income"].clip(lower=1000)), y)
    return {"correlations": out, "income_elasticity": r(lr.slope, 3), "income_r2": r(lr.rvalue ** 2, 3)}


# ---------------------------------------------------------------- delinquency: is there any signal?
def risk(df):
    tests = []
    for col in ["card_category", "gender", "education_level", "marital_status", "job", "state",
                "age_group", "income_group", "payment_method", "expense_type", "car_owner",
                "house_owner", "personal_loan"]:
        tab = pd.crosstab(df[col], df["delinquent_acc"])
        tab = tab[tab.sum(axis=1) >= 30]
        chi2, p, _, _ = stats.chi2_contingency(tab)
        g = df.groupby(col)["delinquent_acc"]
        rates = g.mean()[g.size() >= 30]
        tests.append({"feature": col, "test": "chi-square", "p": float(f"{p:.3g}"),
                      "min_rate": r(rates.min()), "max_rate": r(rates.max())})
    for col in ["income", "credit_limit", "avg_utilization_ratio", "total_revolving_bal",
                "total_trans_amt", "age", "satisfaction"]:
        a, b = df.loc[df.delinquent_acc, col], df.loc[~df.delinquent_acc, col]
        u, p = stats.mannwhitneyu(a, b)
        tests.append({"feature": col, "test": "Mann-Whitney", "p": float(f"{p:.3g}"),
                      "delinquent_median": r(a.median(), 3 if a.median() < 10 else 0), "current_median": r(b.median(), 3 if b.median() < 10 else 0)})
    # Bonferroni: how many survive?
    m = len(tests)
    for t in tests:
        t["significant"] = t["p"] < 0.05 / m

    num = ["income", "credit_limit", "avg_utilization_ratio", "total_revolving_bal", "total_trans_amt",
           "total_trans_count", "age", "dependent_count", "satisfaction", "annual_fees",
           "customer_acq_cost", "interest_earned"]
    cat = ["card_category", "gender", "education_level", "marital_status", "job", "payment_method",
           "expense_type", "income_group"]
    X, y = df[num + cat], df["delinquent_acc"].astype(int)
    cv = StratifiedKFold(5, shuffle=True, random_state=SEED)
    pre = make_column_transformer((StandardScaler(), num),
                                  (OneHotEncoder(handle_unknown="ignore"), cat))
    models = {
        "Logistic regression": make_pipeline(pre, LogisticRegression(max_iter=2000, class_weight="balanced")),
        "Gradient boosting": make_pipeline(pre, HistGradientBoostingClassifier(max_iter=200, learning_rate=0.05,
                                                                               random_state=SEED)),
    }
    auc = {}
    for name, mdl in models.items():
        s = cross_val_score(mdl, X, y, cv=cv, scoring="roc_auc", n_jobs=1)
        auc[name] = {"mean": r(s.mean(), 3), "std": r(s.std(), 3)}
    # what AUC does pure chance give with this many positives? shuffle labels 20x
    rng = np.random.default_rng(SEED)
    null = []
    lr = models["Logistic regression"]
    for _ in range(20):
        null.append(cross_val_score(lr, X, rng.permutation(y), cv=cv, scoring="roc_auc", n_jobs=1).mean())
    by_tier = df.groupby("card_category")["delinquent_acc"].mean()
    return {
        "rate": r(df["delinquent_acc"].mean()), "accounts": int(df["delinquent_acc"].sum()),
        "rate_by_tier": {k: r(v) for k, v in by_tier.items()},
        "tests": sorted(tests, key=lambda t: t["p"]),
        "tests_significant": sum(t["significant"] for t in tests), "tests_total": m,
        "model_auc": auc,
        "chance_auc_95": [r(np.percentile(null, 2.5), 3), r(np.percentile(null, 97.5), 3)],
    }


# ---------------------------------------------------------------- customer segments
SEG_FEATURES = ["total_trans_amt", "total_trans_count", "avg_utilization_ratio", "credit_limit",
                "total_revolving_bal", "income"]


def segments(df):
    X = df[SEG_FEATURES].astype(float).copy()
    for c in ["total_trans_amt", "credit_limit", "income"]:
        X[c] = np.log(X[c].clip(lower=1))
    Z = StandardScaler().fit_transform(X)
    sample = np.random.default_rng(SEED).choice(len(Z), 4000, replace=False)
    scores = {}
    for k in range(3, 8):
        lab = KMeans(k, n_init=10, random_state=SEED).fit_predict(Z)
        scores[k] = silhouette_score(Z[sample], lab[sample])
    # prefer 5 if close (more useful for marketing), otherwise best silhouette
    best = max(scores, key=scores.get)
    k = 5 if scores[5] >= scores[best] - 0.02 else best
    km = KMeans(k, n_init=20, random_state=SEED).fit(Z)
    df["segment_id"] = km.labels_

    prof = df.groupby("segment_id").agg(
        customers=("client_num", "size"), spend=("total_trans_amt", "mean"),
        txns=("total_trans_count", "mean"), util=("avg_utilization_ratio", "mean"),
        limit=("credit_limit", "mean"), balance=("total_revolving_bal", "mean"),
        income=("income", "mean"), bank_income=("bank_income", "mean"),
        activation=("activation_30_days", "mean"), delinq=("delinquent_acc", "mean"),
        satisfaction=("satisfaction", "mean"), age=("age", "mean"))
    allm = df[["total_trans_amt", "avg_utilization_ratio", "credit_limit", "income"]].mean()

    names = {}
    for sid, p in prof.iterrows():
        hi_spend = p.spend > allm.total_trans_amt * 1.6
        hi_limit = p.limit > allm.credit_limit * 1.5
        if hi_spend:
            n = ("Premium spenders", "Highest income and spend. Protect them and offer Gold/Platinum benefits.")
        elif p.util > 0.45:
            n = ("Revolvers", "Carry a big balance on a small limit. Earn the most interest per dollar of limit; watch for stress.")
        elif hi_limit and p.util < 0.15:
            n = ("Underused high limits", "Large limits, little balance. Reactivation offers or limit right-sizing frees capital.")
        elif p.income < allm.income * 0.4:
            n = ("Budget customers", "Low income and small spend. Keep costs low: digital servicing, bill-pay rewards.")
        elif p.util < 0.05:
            n = ("Pay-in-full small limits", "Spend steadily but clear the balance. Limit increases grow spend without much risk.")
        else:
            n = ("Everyday mass market", "Average spend and balance on a Blue card. The volume base of the portfolio.")
        names[sid] = n
    # make names unique if two clusters land on the same label
    seen = {}
    for sid in sorted(names, key=lambda s: -prof.loc[s, "spend"]):
        base = names[sid][0]
        seen[base] = seen.get(base, 0) + 1
        if seen[base] > 1:
            names[sid] = (f"{base} II", names[sid][1])

    out = []
    for sid, p in prof.sort_values("spend", ascending=False).iterrows():
        sub = df[df.segment_id == sid]
        out.append({
            "id": int(sid), "name": names[sid][0], "action": names[sid][1],
            "customers": int(p.customers), "share": r(p.customers / len(df)),
            "revenue_share": r(sub["revenue"].sum() / df["revenue"].sum()),
            "avg_spend": r(p.spend, 0), "avg_txns": r(p.txns, 1), "avg_util": r(p.util, 3),
            "avg_limit": r(p.limit, 0), "avg_balance": r(p.balance, 0), "avg_income": r(p.income, 0),
            "avg_bank_income": r(p.bank_income, 0), "activation": r(p.activation), "delinquency": r(p.delinq),
            "satisfaction": r(p.satisfaction, 2), "avg_age": r(p.age, 1),
            "tiers": sub["card_category"].value_counts().to_dict(),
            "top_expense": sub["expense_type"].value_counts().index[0],
        })
    df["segment"] = df["segment_id"].map(lambda s: names[s][0])
    return {"k": k, "silhouette": {str(a): r(b, 3) for a, b in scores.items()}, "features": SEG_FEATURES,
            "segments": out}


# ---------------------------------------------------------------- upgrade candidates
def upgrades(df):
    silver = df[df.card_category == "Silver"]
    bar_income = silver["income"].quantile(0.5)
    bar_spend = silver["total_trans_amt"].quantile(0.5)
    blue = df[df.card_category == "Blue"]
    cand = blue[(blue.income >= bar_income) & (blue.total_trans_amt >= bar_spend)
                & (~blue.delinquent_acc) & (blue.satisfaction >= 3)].copy()
    fee_gap = df.groupby("card_category")["annual_fees"].mean()
    # spend lift: median silver spend vs median blue spend of the same income band
    cand["score"] = (cand["total_trans_amt"].rank(pct=True) * 0.5 + cand["income"].rank(pct=True) * 0.3
                     + cand["satisfaction"].rank(pct=True) * 0.2)
    top = cand.sort_values("score", ascending=False)
    return {
        "rule": (f"Blue cardholders with income >= ${bar_income:,.0f} and yearly spend >= ${bar_spend:,.0f} "
                 "(the median Silver holder), no delinquent account, satisfaction 3+."),
        "count": len(cand), "share_of_blue": r(len(cand) / len(blue)),
        "avg_spend": r(cand["total_trans_amt"].mean(), 0), "avg_income": r(cand["income"].mean(), 0),
        "fee_by_tier": {k: r(v, 0) for k, v in fee_gap.items()},
        "note": ("Annual fees in this data are not tied to the card tier (Blue and Silver average almost the same), "
                 "so the upgrade case rests on higher limits and spend, not on fees."),
        "top": [{"client": int(x.client_num), "income": int(x.income), "spend": int(x.total_trans_amt),
                 "util": r(x.avg_utilization_ratio, 3), "job": x.job, "state": x.state,
                 "satisfaction": int(x.satisfaction)} for x in top.head(25).itertuples()],
    }


def satisfaction(df):
    rows = []
    for col in ["card_category", "job", "income_group", "segment", "payment_method"]:
        g = df.groupby(col)["satisfaction"].mean()
        h, p = stats.kruskal(*[df.loc[df[col] == v, "satisfaction"] for v in g.index])
        rows.append({"feature": col, "p": float(f"{p:.3g}"), "low": r(g.min(), 2), "high": r(g.max(), 2)})
    return {"mean": r(df["satisfaction"].mean(), 2),
            "dist": df["satisfaction"].value_counts().sort_index().to_dict(), "tests": rows}


def export_rows(df):
    """Column-wise JSON with dictionary-encoded strings: ~10k rows stay small and filter fast."""
    cols = {
        "t": "card_category", "g": "gender", "a": "age_group", "e": "education_level",
        "m": "marital_status", "s": "state", "j": "job", "i": "income_group", "p": "payment_method",
        "x": "expense_type", "seg": "segment",
    }
    out = {"n": len(df), "dict": {}, "col": {}}
    for k, c in cols.items():
        cat = pd.Categorical(df[c].astype(str))
        out["dict"][k] = list(cat.categories)
        out["col"][k] = cat.codes.tolist()
    nums = {"w": ("week_num", 0), "rev": ("revenue", 2), "bi": ("bank_income", 2), "amt": ("total_trans_amt", 0),
            "cnt": ("total_trans_count", 0), "int": ("interest_earned", 2), "lim": ("credit_limit", 0),
            "bal": ("total_revolving_bal", 0), "u": ("avg_utilization_ratio", 3), "inc": ("income", 0),
            "age": ("age", 0), "sat": ("satisfaction", 0), "fee": ("annual_fees", 0),
            "acq": ("customer_acq_cost", 0), "act": ("activation_30_days", 0), "del": ("delinquent_acc", 0),
            "id": ("client_num", 0)}
    for k, (c, d) in nums.items():
        v = df[c].astype(float).round(d)
        out["col"][k] = [int(z) for z in v] if d == 0 else [float(z) for z in v]
    weeks = df.drop_duplicates("week_num").sort_values("week_num")
    out["weeks"] = [{"n": int(w.week_num), "start": str(w.week_start), "q": w.quarter} for w in weeks.itertuples()]
    return out


def main():
    df = load()
    df["activation_30_days"] = df["activation_30_days"].astype(bool)
    df["delinquent_acc"] = df["delinquent_acc"].astype(bool)
    for c in ["revenue", "bank_income", "credit_limit", "interest_earned", "avg_utilization_ratio",
              "first_year_margin"]:
        df[c] = df[c].astype(float)
    ins = {"headline": headline(df), "spend": spend_drivers(df), "risk": risk(df)}
    ins["segments"] = segments(df)
    ins["upgrades"] = upgrades(df)
    ins["satisfaction"] = satisfaction(df)
    ins["quality"] = json.loads((ROOT / "reports" / "data_quality.json").read_text())
    (ROOT / "reports" / "insights.json").write_text(json.dumps(ins, indent=2, default=str))
    pub = ROOT / "dashboard" / "public"
    pub.mkdir(parents=True, exist_ok=True)
    (pub / "insights.json").write_text(json.dumps(ins, default=str))
    (pub / "cards.json").write_text(json.dumps(export_rows(df), separators=(",", ":")))
    # write segment back to Postgres so SQL users get it too
    with psycopg.connect(DSN) as con, con.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS cardlens.customer_segment")
        cur.execute("CREATE TABLE cardlens.customer_segment (client_num bigint PRIMARY KEY "
                    "REFERENCES cardlens.dim_customer, segment text NOT NULL)")
        with cur.copy("COPY cardlens.customer_segment FROM STDIN") as cp:
            for a, b in zip(df.client_num, df.segment):
                cp.write_row((int(a), b))
    h, rk, sg = ins["headline"], ins["risk"], ins["segments"]
    print(json.dumps(h, indent=1))
    print("spend:", ins["spend"]["correlations"][:3], ins["spend"]["income_r2"])
    print("risk:", rk["tests_significant"], "/", rk["tests_total"], rk["model_auc"], rk["chance_auc_95"])
    print("seg k", sg["k"], sg["silhouette"])
    for s in sg["segments"]:
        print(f"  {s['name']:<24} {s['customers']:>5} spend {s['avg_spend']:>7} util {s['avg_util']} "
              f"limit {s['avg_limit']} inc {s['avg_income']} rev% {s['revenue_share']}")
    print("upgrades", ins["upgrades"]["count"], ins["upgrades"]["fee_by_tier"])
    print("sat", ins["satisfaction"]["tests"])


if __name__ == "__main__":
    main()
