import marimo

__generated_with = "0.10.0"
app = marimo.App(width="medium")


@app.cell
def _():
    import sys
    from pathlib import Path

    import marimo as mo

    # src/ を import path に追加(リポジトリ直下から実行される想定)
    repo = Path(__file__).resolve().parents[1]
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))

    from src import jader_etl as etl

    return Path, etl, mo, repo


@app.cell
def _(Path, mo, repo):
    db_path = repo / "data" / "jader.duckdb"
    db_ok = db_path.exists()
    mo.stop(
        not db_ok,
        mo.md(
            f"""
            ###  DuckDB が見つかりません
            まず ETL で `{db_path}` を作成してください:

            ```bash
            uv run python -m src.jader_etl --input data/xxxx.zip --db data/jader.duckdb
            ```
            """
        ),
    )
    return (db_path,)


@app.cell
def _(db_path, etl):
    con = etl.connect(db_path)

    # 頻度上位の医薬品・有害事象を選択肢に(UI を軽く保つため上位のみ)
    top_drugs = etl.top_values(con, "drug", limit=300)
    top_events = etl.top_values(con, "event", limit=300)
    return con, top_drugs, top_events


@app.cell
def _(etl, mo, top_drugs, top_events):
    drug_dd = mo.ui.dropdown(
        options=top_drugs,
        value=top_drugs[0] if top_drugs else None,
        label="医薬品(一般名, 頻度上位300)",
        searchable=True,
    )
    event_dd = mo.ui.dropdown(
        options=top_events,
        value=top_events[0] if top_events else None,
        label="有害事象(頻度上位300)",
        searchable=True,
    )
    inv_dd = mo.ui.dropdown(
        options=["(すべて)", *etl.INVOLVEMENT_VALUES],
        value="被疑薬",
        label="関与区分",
    )
    mo.hstack([drug_dd, event_dd, inv_dd], gap=1)
    return drug_dd, event_dd, inv_dd


@app.cell
def _(con, drug_dd, etl, event_dd, inv_dd, mo):
    mo.stop(drug_dd.value is None or event_dd.value is None)

    involvement = None if inv_dd.value == "(すべて)" else inv_dd.value
    res = etl.compute_signal(con, drug_dd.value, event_dd.value, involvement)
    return involvement, res


@app.cell
def _(mo, res):
    def _fmt(x, nd=2):
        return "—" if x is None else f"{x:.{nd}f}"

    table_md = mo.md(
        f"""
        |            | 事象あり | 事象なし |
        |------------|---------:|---------:|
        | **薬あり** | a = {res.a:,} | b = {res.b:,} |
        | **薬なし** | c = {res.c:,} | d = {res.d:,} |
        """
    )

    ror_line = (
        f"**ROR = {_fmt(res.ror)}**  "
        f"(95%CI {_fmt(res.ror_ci_low)}–{_fmt(res.ror_ci_high)})"
    )
    prr_line = f"**PRR = {_fmt(res.prr)}**  χ² = {_fmt(res.chi2)}"

    def _badge(flag, name):
        return f"✅ {name} シグナル" if flag else f"➖ {name} 非シグナル"

    signal_line = mo.hstack(
        [mo.md(_badge(res.signal_ror, "ROR")), mo.md(_badge(res.signal_prr, "PRR"))],
        justify="start",
        gap=1,
    )

    mo.vstack(
        [
            mo.md(f"### {res.drug} × {res.event}"),
            table_md,
            mo.md(ror_line),
            mo.md(prr_line),
            signal_line,
            mo.md(
                "> シグナル判定: a≥3 かつ ROR の 95%CI 下限>1 (ROR基準) / "
                "a≥3 かつ PRR≥2 かつ χ²≥4 (PRR基準)。"
                "本結果は探索的シグナル検出であり因果関係を示すものではありません。"
            ),
        ]
    )
    return


@app.cell
def _(con, drug_dd, etl, involvement, mo):
    import polars as pl

    # おまけ: 選択中の医薬品に対し、上位有害事象を一括スクリーニング。
    # 2x2 を SQL でまとめて構築し、統計量は polars でベクトル計算(screen_drug)。
    screen = etl.screen_drug(con, drug_dd.value, involvement, top_n=30).with_columns(
        pl.col(["ror", "ror_ci_low", "ror_ci_high", "prr", "chi2"]).round(2)
    )

    mo.vstack(
        [
            mo.md(f"### {drug_dd.value}: 上位有害事象スクリーニング"),
            mo.ui.table(screen, selection=None),
        ]
    )
    return


if __name__ == "__main__":
    app.run()
