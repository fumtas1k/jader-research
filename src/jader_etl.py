"""JADER (PMDA 副作用データベース) の ETL とシグナル検出。

やること:
  1. PMDA 配布の 4 CSV(DEMO/DRUG/HIST/REAC, Shift-JIS/cp932)を読み込み UTF-8 で DuckDB へ
  2. 解析用の正規化ビュー(症例・症例×医薬品・症例×有害事象)を作成
  3. 任意の「医薬品 × 有害事象」の 2x2 分割表から ROR / PRR を計算

設計方針:
  - JADER の列名は日本語かつ全角括弧などの表記ゆれがあるため、列名はハードコードせず
    候補リストから解決する。見つからなければ実際の列一覧を添えて明示的に失敗させる。
  - 症例の重複は「distinct 識別番号」で処理する。JADER の配布ファイルは累積で、
    同一症例が複数レコードを持ちうるため、2x2 は症例単位(distinct case_id)で数える。
  - 同一識別番号は追加報告(報告回数)で複数の版を持ちうる。各テーブルで
    「識別番号ごとに最新(最大)の報告回数の行」だけを解析ビューに流す。
    報告回数列が無い配布版では絞り込みを行わない(従来挙動にフォールバック)。
"""

from __future__ import annotations

import argparse
import math
import sys
import tempfile
import unicodedata
import zipfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

import duckdb
import pandas as pd
import polars as pl

# --- テーブル判定(ファイル名パターン。大文字小文字は無視) ---------------------
TABLE_PATTERNS = {
    "demo": ["demo"],
    "drug": ["drug"],
    "hist": ["hist"],
    "reac": ["reac"],
}

# --- 役割ごとの列名候補(正規化して照合する) ---------------------------------
COLUMN_CANDIDATES = {
    "case_id": ["識別番号"],
    "report_count": ["報告回数"],  # 任意列: 無い配布版では最新報告の絞り込みをスキップ
    "drug_generic": ["医薬品(一般名)", "一般名"],
    "drug_brand": ["医薬品(販売名)", "販売名"],
    "involvement": ["医薬品の関与"],
    "reaction": ["有害事象"],
}


def _normalize(s: str) -> str:
    """全角/半角・空白を吸収した比較用キー。全角括弧（）→ () なども統一。"""
    return unicodedata.normalize("NFKC", str(s)).replace(" ", "").strip()


def resolve_column(columns: list[str], candidates: list[str]) -> str | None:
    """実列名リストから候補に一致する列名を返す。なければ None。"""
    norm_map = {_normalize(c): c for c in columns}
    # 1) 正規化して完全一致
    for cand in candidates:
        key = _normalize(cand)
        if key in norm_map:
            return norm_map[key]
    # 2) 部分一致(前方優先)
    for cand in candidates:
        key = _normalize(cand)
        for norm, original in norm_map.items():
            if key and key in norm:
                return original
    return None


def _require(columns: list[str], role: str) -> str:
    col = resolve_column(columns, COLUMN_CANDIDATES[role])
    if col is None:
        raise ValueError(
            f"必要な列(role={role}, 候補={COLUMN_CANDIDATES[role]})が見つかりません。\n"
            f"実際の列: {columns}\n"
            f"→ src/jader_etl.py の COLUMN_CANDIDATES に実列名を追記してください。"
        )
    return col


# --- 入力ファイルの収集 --------------------------------------------------------
@contextmanager
def _prepared_input(input_path: Path):
    """ZIP なら一時ディレクトリへ展開して返し、終了時に削除する。フォルダはそのまま。"""
    if input_path.is_file() and input_path.suffix.lower() == ".zip":
        with tempfile.TemporaryDirectory(prefix="jader_") as tmpdir:
            with zipfile.ZipFile(input_path) as zf:
                zf.extractall(tmpdir)
            yield Path(tmpdir)
    elif input_path.is_dir():
        yield input_path
    else:
        raise FileNotFoundError(f"ZIP でもフォルダでもありません: {input_path}")


def _collect_csvs(search_dirs: list[Path]) -> dict[str, list[Path]]:
    """CSV フォルダ群から {role: [csv_path, ...]} を解決する。

    JADER は demoCCYYMM-n のように 1 テーブルが複数ファイルに分割配布されることが
    あるため、テーブルごとに一致した全ファイルを返す(後で連結して取り込む)。
    """
    csvs: list[Path] = []
    for d in search_dirs:
        csvs += list(d.rglob("*.csv")) + list(d.rglob("*.CSV"))
    resolved: dict[str, list[Path]] = {}
    for role, patterns in TABLE_PATTERNS.items():
        matched = sorted(
            (c for c in csvs if any(p in c.name.lower() for p in patterns)),
            key=lambda c: c.name,
        )
        if matched:
            resolved[role] = matched
    missing = set(TABLE_PATTERNS) - set(resolved)
    if missing:
        raise FileNotFoundError(
            f"次のテーブルの CSV が見つかりません: {sorted(missing)}\n"
            f"見つかった CSV: {[c.name for c in csvs]}"
        )
    return resolved


# DRUG テーブルは数百万行規模。全件を一度にメモリへ載せず、チャンク単位で DuckDB へ流す。
CHUNK_ROWS = 200_000


def _load_table(con: duckdb.DuckDBPyConnection, role: str, paths: list[Path]) -> list[str]:
    """cp932 の CSV(分割配布なら複数)をチャンク読みして 1 つの DuckDB テーブルへ連結。

    全列を文字列として取り込む(型推論の事故を防ぐ)。実列名リストを返す。
    分割ファイル間で列が一致しない場合は明示的に失敗させる。
    """
    columns: list[str] | None = None
    total = 0
    for path in paths:
        file_rows = 0
        reader = pd.read_csv(
            path, encoding="cp932", dtype=str, keep_default_na=False, chunksize=CHUNK_ROWS
        )
        for chunk in reader:
            chunk.columns = [str(c).strip() for c in chunk.columns]
            con.register("_src_chunk", chunk)
            if columns is None:
                columns = list(chunk.columns)
                con.execute(f"CREATE OR REPLACE TABLE {role} AS SELECT * FROM _src_chunk")
            else:
                if list(chunk.columns) != columns:
                    raise ValueError(
                        f"分割ファイル間で列が一致しません({role}: {path.name})。\n"
                        f"期待: {columns}\n実際: {list(chunk.columns)}"
                    )
                con.execute(f"INSERT INTO {role} SELECT * FROM _src_chunk")
            file_rows += len(chunk)
            con.unregister("_src_chunk")
        total += file_rows
        print(f"  読み込み: {role:5s} <- {path.name} ({file_rows:,} 行)")
    # 0 行の取り込みは黙って通すと「症例 0 件の DB」ができてしまうため明示的に失敗させる
    if columns is None or total == 0:
        raise ValueError(f"CSV にデータ行がありません: {[p.name for p in paths]}")
    return columns


def _qualify_latest(case_col: str, report_col: str | None) -> str:
    """同一識別番号に複数の報告回数が併存する場合、最新(最大)の行だけ残す QUALIFY 句。

    報告回数列が無ければ空文字(絞り込みなし)。数値化できない報告回数は NULL 扱いで、
    その症例の全行が NULL なら IS NOT DISTINCT FROM により全行残る(従来挙動に退化)。
    """
    if report_col is None:
        return ""
    return (
        f'QUALIFY TRY_CAST("{report_col}" AS BIGINT) IS NOT DISTINCT FROM '
        f'MAX(TRY_CAST("{report_col}" AS BIGINT)) OVER (PARTITION BY "{case_col}")'
    )


# --- DuckDB 構築 ---------------------------------------------------------------
def build_database(input_paths: Path | str | list[Path | str], db_path: Path) -> None:
    """ZIP / CSV フォルダ(複数可)から DuckDB を構築する。"""
    if isinstance(input_paths, (str, Path)):
        input_paths = [input_paths]
    paths = [Path(p) for p in input_paths]
    with duckdb.connect(str(db_path)) as con:
        _build_database(con, paths)


def _build_database(con: duckdb.DuckDBPyConnection, input_paths: list[Path]) -> None:
    with ExitStack() as stack:
        search_dirs = [stack.enter_context(_prepared_input(p)) for p in input_paths]
        csvs = _collect_csvs(search_dirs)
        table_columns = {role: _load_table(con, role, files) for role, files in csvs.items()}

    # 列名解決
    demo_cols = table_columns["demo"]
    drug_cols = table_columns["drug"]
    reac_cols = table_columns["reac"]

    case_col_demo = _require(demo_cols, "case_id")
    case_col_drug = _require(drug_cols, "case_id")
    case_col_reac = _require(reac_cols, "case_id")
    drug_generic = _require(drug_cols, "drug_generic")
    involvement = _require(drug_cols, "involvement")
    reaction = _require(reac_cols, "reaction")

    # 報告回数(任意列)。同一識別番号の追加報告は最新版だけを解析対象にする
    rep_demo = resolve_column(demo_cols, COLUMN_CANDIDATES["report_count"])
    rep_drug = resolve_column(drug_cols, COLUMN_CANDIDATES["report_count"])
    rep_reac = resolve_column(reac_cols, COLUMN_CANDIDATES["report_count"])
    for role, rep in [("demo", rep_demo), ("drug", rep_drug), ("reac", rep_reac)]:
        if rep is None:
            print(f"  注意: {role} に報告回数列が無いため最新報告の絞り込みをスキップ")

    # v_demo_latest: 識別番号ごとに最新の報告回数の 1 行(属性解析用に全列を保持)。
    # 報告回数が無い/数値化できない場合は任意の 1 行になる(同一 case の重複は排除)。
    demo_order = (
        f'ORDER BY TRY_CAST("{rep_demo}" AS BIGINT) DESC NULLS LAST' if rep_demo else ""
    )
    con.execute(f'''
        CREATE OR REPLACE VIEW v_demo_latest AS
        SELECT * FROM demo
        WHERE "{case_col_demo}" IS NOT NULL AND "{case_col_demo}" <> ''
        QUALIFY row_number() OVER (PARTITION BY "{case_col_demo}" {demo_order}) = 1;
    ''')

    # 正規化ビュー: 症例単位(distinct)で数えられる形に。
    # drug/reac は「識別番号ごとの最新報告回数の行」だけを入力にする
    # (1 症例に複数の薬・事象は正当なので、行数ではなく報告回数で絞る)
    con.execute(f'''
        CREATE OR REPLACE VIEW v_case AS
        SELECT DISTINCT "{case_col_demo}" AS case_id FROM v_demo_latest;
    ''')
    con.execute(f'''
        CREATE OR REPLACE VIEW v_case_drug AS
        SELECT DISTINCT
            "{case_col_drug}"  AS case_id,
            "{drug_generic}"   AS drug,
            "{involvement}"    AS involvement
        FROM (
            SELECT * FROM drug
            WHERE "{case_col_drug}" IS NOT NULL AND "{case_col_drug}" <> ''
            {_qualify_latest(case_col_drug, rep_drug)}
        )
        WHERE "{drug_generic}" IS NOT NULL AND "{drug_generic}" <> '';
    ''')
    con.execute(f'''
        CREATE OR REPLACE VIEW v_case_event AS
        SELECT DISTINCT
            "{case_col_reac}" AS case_id,
            "{reaction}"      AS event
        FROM (
            SELECT * FROM reac
            WHERE "{case_col_reac}" IS NOT NULL AND "{case_col_reac}" <> ''
            {_qualify_latest(case_col_reac, rep_reac)}
        )
        WHERE "{reaction}" IS NOT NULL AND "{reaction}" <> '';
    ''')

    n_demo_valid = con.execute(
        f"SELECT COUNT(*) FROM demo "
        f"WHERE \"{case_col_demo}\" IS NOT NULL AND \"{case_col_demo}\" <> ''"
    ).fetchone()[0]
    n_case = con.execute("SELECT COUNT(*) FROM v_case").fetchone()[0]
    if n_demo_valid > n_case:
        print(f"  DEMO 重複報告の集約: {n_demo_valid - n_case:,} 行(最新の報告回数を採用)")
    n_drug = con.execute("SELECT COUNT(DISTINCT drug) FROM v_case_drug").fetchone()[0]
    n_event = con.execute("SELECT COUNT(DISTINCT event) FROM v_case_event").fetchone()[0]
    print(f"  症例(distinct case_id): {n_case:,}")
    print(f"  医薬品(一般名, distinct): {n_drug:,}")
    print(f"  有害事象(distinct):       {n_event:,}")


# --- シグナル検出 --------------------------------------------------------------
@dataclass
class SignalResult:
    drug: str
    event: str
    involvement: str | None
    a: int
    b: int
    c: int
    d: int
    ror: float | None
    ror_ci_low: float | None
    ror_ci_high: float | None
    prr: float | None
    chi2: float | None
    signal_ror: bool
    signal_prr: bool

    def as_dict(self) -> dict:
        return self.__dict__.copy()


# 関与区分の代表値(値が無ければ None で全件対象)。notebooks の UI 選択肢もここを参照。
INVOLVEMENT_VALUES = ["被疑薬", "併用薬", "相互作用"]


def _two_by_two(
    con: duckdb.DuckDBPyConnection,
    drug: str,
    event: str,
    involvement: str | None,
) -> tuple[int, int, int, int]:
    inv_clause = ""
    params: list = [drug]
    if involvement:
        inv_clause = "AND involvement = ?"
        params = [drug, involvement]

    sql = f'''
        WITH flags AS (
            SELECT
                c.case_id,
                c.case_id IN (
                    SELECT case_id FROM v_case_drug WHERE drug = ? {inv_clause}
                ) AS has_drug,
                c.case_id IN (
                    SELECT case_id FROM v_case_event WHERE event = ?
                ) AS has_event
            FROM v_case c
        )
        SELECT
            SUM(CASE WHEN has_drug AND has_event           THEN 1 ELSE 0 END) AS a,
            SUM(CASE WHEN has_drug AND NOT has_event        THEN 1 ELSE 0 END) AS b,
            SUM(CASE WHEN NOT has_drug AND has_event        THEN 1 ELSE 0 END) AS c,
            SUM(CASE WHEN NOT has_drug AND NOT has_event    THEN 1 ELSE 0 END) AS d
        FROM flags;
    '''
    row = con.execute(sql, params + [event]).fetchone()
    a, b, c, d = (int(x or 0) for x in row)
    return a, b, c, d


def compute_signal(
    con: duckdb.DuckDBPyConnection,
    drug: str,
    event: str,
    involvement: str | None = None,
    min_cases: int = 3,
) -> SignalResult:
    """1 つの医薬品×有害事象について ROR / PRR とシグナル判定を返す。

    ROR = ad/bc,  SE(lnROR)=sqrt(1/a+1/b+1/c+1/d),  95%CI = exp(lnROR ± 1.96 SE)
    PRR = [a/(a+b)] / [c/(c+d)]
    シグナル(ROR): a>=min_cases かつ ROR の 95%CI 下限 > 1
    シグナル(PRR): a>=min_cases かつ PRR>=2 かつ chi2>=4
    """
    a, b, c, d = _two_by_two(con, drug, event, involvement)

    ror = ror_low = ror_high = prr = chi2 = None
    if a > 0 and b > 0 and c > 0 and d > 0:
        ror = (a * d) / (b * c)
        se = math.sqrt(1 / a + 1 / b + 1 / c + 1 / d)
        ror_low = math.exp(math.log(ror) - 1.96 * se)
        ror_high = math.exp(math.log(ror) + 1.96 * se)
        prr = (a / (a + b)) / (c / (c + d))
        # Pearson chi-square(連続補正なし)
        n = a + b + c + d
        exp_a = (a + b) * (a + c) / n
        exp_b = (a + b) * (b + d) / n
        exp_c = (c + d) * (a + c) / n
        exp_d = (c + d) * (b + d) / n
        chi2 = sum(
            (o - e) ** 2 / e
            for o, e in ((a, exp_a), (b, exp_b), (c, exp_c), (d, exp_d))
        )

    signal_ror = bool(a >= min_cases and ror_low is not None and ror_low > 1.0)
    signal_prr = bool(
        a >= min_cases and prr is not None and prr >= 2.0 and chi2 is not None and chi2 >= 4.0
    )

    return SignalResult(
        drug=drug,
        event=event,
        involvement=involvement,
        a=a, b=b, c=c, d=d,
        ror=ror, ror_ci_low=ror_low, ror_ci_high=ror_high,
        prr=prr, chi2=chi2,
        signal_ror=signal_ror, signal_prr=signal_prr,
    )


def connect(db_path: str | Path) -> duckdb.DuckDBPyConnection:
    return duckdb.connect(str(db_path), read_only=True)


# --- polars ベースの取り出し・集計 --------------------------------------------
# 方針: cp932 の入口は pandas のまま。DuckDB から取り出した後の整形・統計は polars。
def top_values(
    con: duckdb.DuckDBPyConnection,
    target: str,
    limit: int = 300,
) -> list[str]:
    """頻度上位の医薬品(一般名)または有害事象を返す。target は 'drug' か 'event'。"""
    if target == "drug":
        sql = """
            SELECT drug AS name FROM v_case_drug
            GROUP BY drug ORDER BY COUNT(DISTINCT case_id) DESC LIMIT ?
        """
    elif target == "event":
        sql = """
            SELECT event AS name FROM v_case_event
            GROUP BY event ORDER BY COUNT(DISTINCT case_id) DESC LIMIT ?
        """
    else:
        raise ValueError("target は 'drug' か 'event' を指定してください")
    return con.execute(sql, [limit]).pl()["name"].to_list()


def _add_stats(df: pl.DataFrame, min_cases: int = 3) -> pl.DataFrame:
    """a,b,c,d 列を持つ polars DF に ROR/PRR/χ²/シグナル判定を列追加(ベクトル化)。"""
    a, b, c, d = pl.col("a"), pl.col("b"), pl.col("c"), pl.col("d")
    n = a + b + c + d
    valid = (a > 0) & (b > 0) & (c > 0) & (d > 0)

    ror = (a * d) / (b * c)
    se = (1 / a + 1 / b + 1 / c + 1 / d).sqrt()
    prr = (a / (a + b)) / (c / (c + d))
    # Pearson χ²(連続補正なし)
    chi2 = (
        ((a - (a + b) * (a + c) / n) ** 2) / ((a + b) * (a + c) / n)
        + ((b - (a + b) * (b + d) / n) ** 2) / ((a + b) * (b + d) / n)
        + ((c - (c + d) * (a + c) / n) ** 2) / ((c + d) * (a + c) / n)
        + ((d - (c + d) * (b + d) / n) ** 2) / ((c + d) * (b + d) / n)
    )

    df = df.with_columns(
        pl.when(valid).then(ror).otherwise(None).alias("ror"),
        pl.when(valid).then((ror.log() - 1.96 * se).exp()).otherwise(None).alias("ror_ci_low"),
        pl.when(valid).then((ror.log() + 1.96 * se).exp()).otherwise(None).alias("ror_ci_high"),
        pl.when(valid).then(prr).otherwise(None).alias("prr"),
        pl.when(valid).then(chi2).otherwise(None).alias("chi2"),
    )
    return df.with_columns(
        (
            (pl.col("a") >= min_cases) & (pl.col("ror_ci_low") > 1.0)
        ).fill_null(False).alias("signal_ror"),
        (
            (pl.col("a") >= min_cases) & (pl.col("prr") >= 2.0) & (pl.col("chi2") >= 4.0)
        ).fill_null(False).alias("signal_prr"),
    )


def screen_drug(
    con: duckdb.DuckDBPyConnection,
    drug: str,
    involvement: str | None = None,
    top_n: int = 30,
    min_cases: int = 3,
) -> pl.DataFrame:
    """1 つの医薬品について、共起する有害事象の 2x2 を一括構築し ROR/PRR を計算。

    2x2 を SQL で全事象ぶん一度に作り、統計量は polars でベクトル計算する。
    戻り値は ROR 降順に並んだ polars DataFrame。

    母集団は compute_signal と同じく v_case(DEMO 由来)。DRUG/REAC 側にしか
    現れない識別番号を除外しないと d が負になりうるため、必ず v_case と突合する。
    """
    inv_clause = ""
    dcase_params: list = [drug]
    if involvement:
        inv_clause = "AND cd.involvement = ?"
        dcase_params = [drug, involvement]

    n_total = con.execute("SELECT COUNT(*) FROM v_case").fetchone()[0]
    drug_total = con.execute(
        f"""
        SELECT COUNT(DISTINCT cd.case_id)
        FROM v_case_drug cd JOIN v_case USING (case_id)
        WHERE cd.drug = ? {inv_clause}
        """,
        dcase_params,
    ).fetchone()[0]

    # 事象ごとに n_event(事象を持つ症例数)と a(そのうち当該薬の症例数)
    sql = f"""
        WITH dcases AS (
            SELECT DISTINCT cd.case_id
            FROM v_case_drug cd JOIN v_case USING (case_id)
            WHERE cd.drug = ? {inv_clause}
        ),
        ecases AS (
            SELECT DISTINCT ce.case_id, ce.event
            FROM v_case_event ce JOIN v_case USING (case_id)
        )
        SELECT
            e.event AS event,
            COUNT(DISTINCT e.case_id) AS n_event,
            COUNT(DISTINCT dc.case_id) AS a
        FROM ecases e
        LEFT JOIN dcases dc ON e.case_id = dc.case_id
        GROUP BY e.event
        ORDER BY a DESC
        LIMIT ?
    """
    df = con.execute(sql, dcase_params + [top_n]).pl()

    # 2x2 を polars で補完: b=薬あり-a, c=事象あり-a, d=残り
    df = df.with_columns(
        (pl.lit(drug_total) - pl.col("a")).alias("b"),
        (pl.col("n_event") - pl.col("a")).alias("c"),
    ).with_columns(
        (pl.lit(n_total) - pl.col("a") - pl.col("b") - pl.col("c")).alias("d")
    )

    df = _add_stats(df, min_cases=min_cases)
    return df.select(
        "event", "a", "b", "c", "d",
        "ror", "ror_ci_low", "ror_ci_high", "prr", "chi2",
        "signal_ror", "signal_prr",
    ).sort("ror", descending=True, nulls_last=True)


# --- CLI -----------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="JADER を DuckDB に構築する")
    p.add_argument(
        "--input", required=True, nargs="+",
        help="JADER の ZIP か CSV フォルダ(複数指定可。分割配布はまとめて渡す)",
    )
    p.add_argument("--db", default="data/jader.duckdb", help="出力 DuckDB パス")
    args = p.parse_args(argv)

    input_paths = [Path(x) for x in args.input]
    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # 一時ファイルに構築してから置き換える(途中失敗で壊れた DB を残さない)。
    # 常にゼロから作るクリーンビルド(再現性優先)。
    tmp_db = db_path.with_name(db_path.name + ".building")
    tmp_db.unlink(missing_ok=True)

    print(f"JADER 構築: {[str(x) for x in input_paths]} -> {db_path}")
    try:
        build_database(input_paths, tmp_db)
    except BaseException:
        tmp_db.unlink(missing_ok=True)
        raise
    tmp_db.replace(db_path)
    print("完了。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
