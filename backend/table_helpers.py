import numpy as np
import pandas as pd


def pad(arr, n):
    """Right-pad a list/array with NaN to length n, unchanged if already >= n."""
    lst = list(arr)
    return lst + [np.nan] * (n - len(lst))


def round_and_pad(arr, n, decimals=15):
    """Round finite values to `decimals` places, then pad to length n with NaN."""
    lst = []
    for v in arr:
        if np.isfinite(v):
            lst.append(round(float(v), decimals))
        else:
            lst.append(v)
    return lst + [np.nan] * (n - len(lst))


def combine_padded(df_a, df_b):
    """Combine two DataFrames of different lengths side by side into one,
    padding whichever is shorter with NaN so every column ends up the same
    length. Used only for a one-off Excel export (never displayed in the
    app), since a real per-sample table can be far longer than a per-cycle
    table, and padding the shorter one up to match is a lot of empty cells.
    """
    n = max(len(df_a), len(df_b))
    cols = {}
    for col in df_a.columns:
        cols[col] = pad(df_a[col], n)
    for col in df_b.columns:
        cols[col] = pad(df_b[col], n)
    return pd.DataFrame(cols)
