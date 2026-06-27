import re
from datetime import datetime
from typing import Optional

import pandas as pd

DATE_FORMATS = ["%d-%m-%Y", "%Y/%m/%d", "%Y-%m-%d"]


def normalize_date(raw: Optional[str]) -> Optional[str]:
    if not raw or not isinstance(raw, str) or not raw.strip():
        return None
    raw = raw.strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def normalize_amount(raw) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw).strip()
    s = re.sub(r"[^0-9.\-]", "", s)
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def clean_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()

    df["date"] = df["date"].apply(normalize_date)
    df["amount"] = df["amount"].apply(normalize_amount)
    df["status"] = df["status"].astype(str).str.upper().str.strip()
    df["currency"] = df["currency"].astype(str).str.upper().str.strip()
    df["category"] = df["category"].fillna("").astype(str).str.strip()
    df.loc[df["category"] == "", "category"] = "Uncategorised"
    df["merchant"] = df["merchant"].astype(str).str.strip()
    df["notes"] = df["notes"].fillna("").astype(str).str.strip()
    df["account_id"] = df["account_id"].astype(str).str.strip()
    df["txn_id"] = df["txn_id"].astype(str).str.strip()
    df.loc[df["txn_id"].isin(["", "nan", "None"]), "txn_id"] = None

    dedup_cols = ["txn_id", "date", "merchant", "amount", "currency", "account_id"]
    df = df.drop_duplicates(subset=dedup_cols, keep="first").reset_index(drop=True)

    return df
