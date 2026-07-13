"""JADER (PMDA 副作用データベース) の ETL とシグナル検出。

やること:
  1. PMDA 配布の 4 CSV(DEMO/DRUG/HIST/REAC, Shift-JIS/cp932)を読み込み UTF-8 で DuckDB へ
  2. 解析用の正規化ビュー(症例・症例×医薬品・症例×有害事象)を作成
  3. 任意の「医薬品 × 有害事象」の 2x2 分割表から ROR / PRR を計算

設計方針:
  - JADER の列名は日本語かつ全角括弧などの表記ゆれがあるため、列名はハードコードせず
    候補リストから解決する。見つからなければ実際の列一覧を添えて明示的に失敗させる。
  - 集計は症例単位(distinct 識別番号)。1 症例が複数の薬・事象レコードを持つため、
    2x2 は行数ではなく distinct case_id で数える。

重複についての注意:
  - JADER の識別番号は配布時点で既に最新状態に集約済み(1 識別番号 = 1 症例)。
    FAERS の CASEID/CASEVERSION のような「同一症例の複数版から最新を選ぶ」処理は
    JADER には不要かつ不可能(主キーは識別番号のみ)。「報告回数」列は版番号ではなく
    症例ごとの通算報告回数という属性値なので、重複排除には使えない。
  - 一方、PMDA の readme が明記するとおり「同一の症例が複数の報告者から別々に報告され、
    別々の識別番号で重複掲載される」ことがある。これは識別番号では消せず名寄せが必要で、
    文献上も困難とされる。本ツールはこの報告者違いの重複を除去しない(既知の限界)。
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
from datetime import datetime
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
    "drug_generic": ["医薬品(一般名)", "一般名"],
    "drug_brand": ["医薬品(販売名)", "販売名"],
    "involvement": ["医薬品の関与"],
    "reaction": ["有害事象"],
    # --- dedup 補助列(hard-require しない。無いと degrade) ---
    # sex/age/onset_date が欠けると重複排除を無効化(全症例単独グループ)。
    # report_period は重複キーではなく代表症例のタイブレーク専用。
    "sex": ["性別"],
    "age": ["年齢"],
    "report_period": ["報告年度・四半期", "報告年度"],  # タイブレーク専用
    "onset_date": ["有害事象の発現日", "発現日"],
}


# 前後から除去する文字集合。スカラー版(str.strip)と polars 版(str.strip_chars)で
# 既定の空白集合が食い違う(Python は C0 制御 U+001C–U+001F を空白扱い、polars の
# Unicode White_Space は非空白)ため、明示的に同一集合を共有して byte 一致を保証する。
# C0 制御(U+0000–U+001F)+ 半角空白を網羅(NFKC で全角/NBSP 空白は半角空白に畳まれる)。
_STRIP_CHARS = "".join(chr(c) for c in range(0x20)) + " "


def _normalize(s: str) -> str:
    """全角/半角・空白を吸収した比較用キー。全角括弧（）→ () なども統一。

    重複グループ判定・正規化マッチングの単一の正規化ロジック(スカラー版)。
    polars 版 `_normalize_value_expr` と必ず一致させること
    (`test_normalize_scalar_matches_expr` が担保)。
    """
    return unicodedata.normalize("NFKC", str(s)).replace(" ", "").strip(_STRIP_CHARS)


def _normalize_value_expr(col: str) -> pl.Expr:
    """`_normalize` の polars 式版。列 `col` を同一ロジックで正規化する。

    dedup キー構築(drug_set/pt_set)と正規化マッチングテーブル構築の両方で使い、
    「キー側の正規化」と「照合側の正規化」を byte 一致させる(F2 対策の要)。
    """
    return (
        pl.col(col).str.normalize("NFKC").str.replace_all(" ", "").str.strip_chars(_STRIP_CHARS)
    )


def normalize_onset(value: str | None) -> str | None:
    """有害事象の発現日を「厳密に8桁の妥当な暦日」に正規化する。

    JADER の発現日は混在精度(YYYYMMDD 76%, YYYYMM 9%, その他)。重複判定では
    保守側に倒し、8桁 YYYYMMDD かつ妥当な暦日のときだけ採用する。それ以外
    (6桁/4桁/区切り入り/無効暦日/欠損)は None を返し、重複確定に使わない。
    """
    if value is None:
        return None
    s = str(value).strip()
    if len(s) != 8 or not s.isdigit():
        return None
    try:
        datetime.strptime(s, "%Y%m%d")
    except ValueError:
        return None
    return s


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

    # 正規化ビュー: 症例単位(distinct)で数えられる形に。
    # 識別番号は配布時点で既に最新状態に集約済みなので、追加の版選択はしない
    # (詳細と既知の限界はモジュール docstring の「重複についての注意」を参照)。
    con.execute(f'''
        CREATE OR REPLACE VIEW v_case AS
        SELECT DISTINCT "{case_col_demo}" AS case_id FROM demo
        WHERE "{case_col_demo}" IS NOT NULL AND "{case_col_demo}" <> '';
    ''')
    con.execute(f'''
        CREATE OR REPLACE VIEW v_case_drug AS
        SELECT DISTINCT
            "{case_col_drug}"  AS case_id,
            "{drug_generic}"   AS drug,
            "{involvement}"    AS involvement
        FROM drug
        WHERE "{case_col_drug}" IS NOT NULL AND "{case_col_drug}" <> ''
          AND "{drug_generic}"  IS NOT NULL AND "{drug_generic}"  <> '';
    ''')
    con.execute(f'''
        CREATE OR REPLACE VIEW v_case_event AS
        SELECT DISTINCT
            "{case_col_reac}" AS case_id,
            "{reaction}"      AS event
        FROM reac
        WHERE "{case_col_reac}" IS NOT NULL AND "{case_col_reac}" <> ''
          AND "{reaction}"      IS NOT NULL AND "{reaction}"      <> '';
    ''')

    n_case = con.execute("SELECT COUNT(*) FROM v_case").fetchone()[0]
    n_drug = con.execute("SELECT COUNT(DISTINCT drug) FROM v_case_drug").fetchone()[0]
    n_event = con.execute("SELECT COUNT(DISTINCT event) FROM v_case_event").fetchone()[0]
    print(f"  症例(distinct case_id): {n_case:,}")
    print(f"  医薬品(一般名, distinct): {n_drug:,}")
    print(f"  有害事象(distinct):       {n_event:,}")

    _build_norm_views(con)
    _build_dedup(con, demo_cols, drug_cols, reac_cols)


def _build_norm_views(con: duckdb.DuckDBPyConnection) -> None:
    """正規化マッチング用ビュー v_case_drug_norm / v_case_event_norm を作る。

    dedup=True の 2×2 照合専用。dedup キーは薬剤名/PT を NFKC 正規化して束ねるため、
    照合側も同じ正規化名で突合しないと、統合された代表症例が生値照合から脱落する
    (F2)。DuckDB は NFKC を持たないので polars で正規化して materialize する。
    既定(dedup=False)は v_case_drug / v_case_event(生値)のままで不変。
    """
    drug_norm = (
        con.execute("SELECT case_id, drug, involvement FROM v_case_drug")
        .pl()
        .with_columns(_normalize_value_expr("drug"))
        .unique()
    )
    con.register("_drug_norm_df", drug_norm)
    con.execute("CREATE OR REPLACE TABLE case_drug_norm AS SELECT * FROM _drug_norm_df")
    con.unregister("_drug_norm_df")
    con.execute("CREATE OR REPLACE VIEW v_case_drug_norm AS SELECT * FROM case_drug_norm")

    event_norm = (
        con.execute("SELECT case_id, event FROM v_case_event")
        .pl()
        .with_columns(_normalize_value_expr("event"))
        .unique()
    )
    con.register("_event_norm_df", event_norm)
    con.execute("CREATE OR REPLACE TABLE case_event_norm AS SELECT * FROM _event_norm_df")
    con.unregister("_event_norm_df")
    con.execute("CREATE OR REPLACE VIEW v_case_event_norm AS SELECT * FROM case_event_norm")


def _build_dedup(
    con: duckdb.DuckDBPyConnection,
    demo_cols: list[str],
    drug_cols: list[str],
    reac_cols: list[str],
) -> None:
    """決定論キーで症例を束ね、非破壊の重複グループ表とビューを作る。

    キー = 性別 + 年齢層 + 被疑薬成分集合 + PT集合 + 8桁発現日(全一致)。
    欠損・曖昧値を含む症例は単独グループ。補助列が無ければ全症例単独に degrade。
    代表選定は 2×2 に影響しない(グループ内はキー一致)。provenance 用に
    demo 非空列数 → 報告年度四半期(文字列降順)→ 識別番号(大きい)で決定的に1件選ぶ
    (タイブレークは決定性のみ保証。四半期の辞書順は厳密な新旧順ではない)。
    """
    case_demo = _require(demo_cols, "case_id")
    case_drug = _require(drug_cols, "case_id")
    case_reac = _require(reac_cols, "case_id")
    generic = _require(drug_cols, "drug_generic")
    involvement = _require(drug_cols, "involvement")
    reaction = _require(reac_cols, "reaction")
    sex_col = resolve_column(demo_cols, COLUMN_CANDIDATES["sex"])
    age_col = resolve_column(demo_cols, COLUMN_CANDIDATES["age"])
    period_col = resolve_column(demo_cols, COLUMN_CANDIDATES["report_period"])
    onset_col = resolve_column(reac_cols, COLUMN_CANDIDATES["onset_date"])

    cases = con.execute("SELECT case_id FROM v_case").pl()

    # 補助列(性別・年齢・発現日)が揃わなければ重複排除を無効化(全員単独グループ)。
    # 「黙ってスキップしない」方針に沿い、どの列が欠けて無効化したかを明示する。
    if sex_col is None or age_col is None or onset_col is None:
        missing = [
            name
            for name, col in [("性別", sex_col), ("年齢", age_col), ("発現日", onset_col)]
            if col is None
        ]
        print(f"  重複排除を無効化(補助列欠如: {', '.join(missing)})— 全症例を単独グループとする")
        dup = cases.with_columns(
            pl.int_range(0, pl.len()).alias("dup_group_id"),
            pl.lit(True).alias("is_representative"),
        )
        _write_dupgroup(con, dup)
        return

    # 被疑薬成分集合(NFKC 正規化 → distinct → ソート → 連結)
    inv_val = INVOLVEMENT_VALUES[0]
    drug_pairs = con.execute(
        f'SELECT DISTINCT "{case_drug}" AS case_id, "{generic}" AS v FROM drug '
        f'WHERE "{involvement}" = \'{inv_val}\' AND "{generic}" IS NOT NULL '
        f'AND "{generic}" <> \'\' AND "{case_drug}" IS NOT NULL AND "{case_drug}" <> \'\''
    ).pl()
    # 集合内側の区切りは ␞(U+241E)。外側のキー連結(␟, U+241F)と別文字にすることで、
    # 薬剤名/PT に "|" 等が混じっても集合境界とフィールド境界が衝突しないようにする。
    drug_set = (
        drug_pairs.with_columns(_normalize_value_expr("v"))
        .group_by("case_id")
        .agg(pl.col("v").unique().sort().str.join("␞").alias("drug_set"))
    )

    # PT集合
    pt_rows = con.execute(
        f'SELECT DISTINCT "{case_reac}" AS case_id, "{reaction}" AS v FROM reac '
        f'WHERE "{reaction}" IS NOT NULL AND "{reaction}" <> \'\' '
        f'AND "{case_reac}" IS NOT NULL AND "{case_reac}" <> \'\''
    ).pl()
    pt_set = (
        pt_rows.with_columns(_normalize_value_expr("v"))
        .group_by("case_id")
        .agg(pl.col("v").unique().sort().str.join("␞").alias("pt_set"))
    )

    # 発現日 → 症例内で最早の妥当8桁(distinct 値だけ正規化して高速化)
    onset_rows = con.execute(
        f'SELECT "{case_reac}" AS case_id, "{onset_col}" AS onset FROM reac '
        f'WHERE "{case_reac}" IS NOT NULL AND "{case_reac}" <> \'\''
    ).pl()
    onset_map = onset_rows.select("onset").unique().with_columns(
        pl.col("onset").map_elements(normalize_onset, return_dtype=pl.String).alias("onset_norm")
    )
    onset_min = (
        onset_rows.join(onset_map, on="onset", how="left")
        .filter(pl.col("onset_norm").is_not_null())
        .group_by("case_id")
        .agg(pl.col("onset_norm").min().alias("onset_min"))
    )

    # demo 特徴量(性別・年齢・報告年度四半期・非空列数)。
    # demo は累積配布で同一識別番号が別版(属性更新)で複数行入りうるため、
    # 症例ごとに決定的に1行を選ぶ(keep="first" だとファイル読込順で採用属性が変わる)。
    demo_df = con.execute(
        "SELECT " + ", ".join(f'"{c}"' for c in demo_cols) + " FROM demo"
    ).pl()
    nonempty = pl.sum_horizontal(
        [
            (pl.col(c).is_not_null() & (pl.col(c).str.strip_chars() != "")).cast(pl.Int32)
            for c in demo_cols
        ]
    ).alias("nonempty")
    period_expr = (
        pl.col(period_col).alias("period") if period_col else pl.lit("").alias("period")
    )
    demo_feat = (
        demo_df.select(
            pl.col(case_demo).alias("case_id"),
            pl.col(sex_col).alias("sex"),
            pl.col(age_col).alias("age"),
            period_expr,
            nonempty,
        )
        # 代表選定と同じ規則: 非空列数↓ → 四半期↓ → 性別・年齢の辞書順で先頭を採る。
        .sort(
            ["case_id", "nonempty", "period", "sex", "age"],
            descending=[False, True, True, False, False],
            nulls_last=True,
        )
        .group_by("case_id", maintain_order=True)
        .first()
    )

    feat = (
        cases.join(demo_feat, on="case_id", how="left")
        .join(drug_set, on="case_id", how="left")
        .join(pt_set, on="case_id", how="left")
        .join(onset_min, on="case_id", how="left")
    )

    # キー妥当性: 性別は空/不明でない、年齢は数字始まりの年齢層、成分/PT/発現日あり
    age_valid = pl.col("age").fill_null("").str.contains(r"^[0-9]")
    sex_valid = (
        pl.col("sex").fill_null("").str.strip_chars().is_in(["", "不明"]).not_()
    )
    key_valid = (
        sex_valid
        & age_valid
        & pl.col("drug_set").is_not_null()
        & pl.col("pt_set").is_not_null()
        & pl.col("onset_min").is_not_null()
    )
    feat = feat.with_columns(
        key_valid.alias("key_valid"),
        pl.col("period").fill_null(""),
        pl.col("nonempty").fill_null(0),
    ).with_columns(
        pl.when(key_valid)
        .then(pl.concat_str(["sex", "age", "drug_set", "pt_set", "onset_min"], separator="␟"))
        .otherwise(None)
        .alias("key")
    )

    # グループID: 妥当キーは同一キーで同一ID、無効キーは各自ユニークID
    valid = feat.filter(pl.col("key_valid")).with_columns(
        (pl.col("key").rank("dense").cast(pl.Int64) - 1).alias("dup_group_id")
    )
    max_gid = int(valid["dup_group_id"].max()) if valid.height else -1
    invalid = feat.filter(pl.col("key_valid").not_()).with_columns(
        (pl.lit(max_gid + 1) + pl.int_range(0, pl.len())).alias("dup_group_id")
    )
    allrows = pl.concat(
        [
            valid.select("case_id", "dup_group_id", "nonempty", "period"),
            invalid.select("case_id", "dup_group_id", "nonempty", "period"),
        ]
    )

    # 代表: グループ内で 非空列数↓ → 報告年度四半期↓ → 識別番号↓ の先頭
    ordered = allrows.sort(
        ["dup_group_id", "nonempty", "period", "case_id"],
        descending=[False, True, True, True],
    )
    reps = ordered.group_by("dup_group_id", maintain_order=True).first().select(
        "dup_group_id", pl.col("case_id").alias("rep_id")
    )
    dup = (
        allrows.join(reps, on="dup_group_id", how="left")
        .with_columns((pl.col("case_id") == pl.col("rep_id")).alias("is_representative"))
        .select("case_id", "dup_group_id", "is_representative")
    )
    _write_dupgroup(con, dup)


def _write_dupgroup(con: duckdb.DuckDBPyConnection, dup: pl.DataFrame) -> None:
    """重複グループ DataFrame を DuckDB へ書き、ビュー v_case_dupgroup / v_case_dedup を作る。"""
    con.register("_dupgroup_df", dup)
    con.execute("CREATE OR REPLACE TABLE case_dupgroup AS SELECT * FROM _dupgroup_df")
    con.unregister("_dupgroup_df")
    con.execute("CREATE OR REPLACE VIEW v_case_dupgroup AS SELECT * FROM case_dupgroup")
    con.execute(
        "CREATE OR REPLACE VIEW v_case_dedup AS "
        "SELECT case_id FROM case_dupgroup WHERE is_representative"
    )
    n_case = con.execute("SELECT COUNT(*) FROM v_case").fetchone()[0]
    n_rep = con.execute("SELECT COUNT(*) FROM v_case_dedup").fetchone()[0]
    print(f"  重複グループ: 代表 {n_rep:,} / 全 {n_case:,} 症例(重複候補 {n_case - n_rep:,})")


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


def _population(dedup: bool, involvement: str | None) -> str:
    """2x2 の母集団ビュー名を返す。dedup 母集団は被疑薬解析専用。"""
    if not dedup:
        return "v_case"
    if involvement != "被疑薬":
        raise ValueError(
            "dedup=True は involvement='被疑薬' のときのみ使えます"
            "(重複キーは被疑薬成分で束ねるため、併用薬/相互作用/全関与の解析には使えません)。"
        )
    return "v_case_dedup"


def _two_by_two(
    con: duckdb.DuckDBPyConnection,
    drug: str,
    event: str,
    involvement: str | None,
    population: str = "v_case",
    dedup: bool = False,
) -> tuple[int, int, int, int]:
    # dedup 母集団では正規化名で照合(dedup キーの束ね方と揃える。F2 対策)。
    drug_tbl = "v_case_drug_norm" if dedup else "v_case_drug"
    event_tbl = "v_case_event_norm" if dedup else "v_case_event"
    if dedup:
        drug, event = _normalize(drug), _normalize(event)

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
                    SELECT case_id FROM {drug_tbl} WHERE drug = ? {inv_clause}
                ) AS has_drug,
                c.case_id IN (
                    SELECT case_id FROM {event_tbl} WHERE event = ?
                ) AS has_event
            FROM {population} c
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
    dedup: bool = False,
) -> SignalResult:
    """1 つの医薬品×有害事象について ROR / PRR とシグナル判定を返す。

    ROR = ad/bc,  SE(lnROR)=sqrt(1/a+1/b+1/c+1/d),  95%CI = exp(lnROR ± 1.96 SE)
    PRR = [a/(a+b)] / [c/(c+d)]
    シグナル(ROR): a>=min_cases かつ ROR の 95%CI 下限 > 1
    シグナル(PRR): a>=min_cases かつ PRR>=2 かつ chi2>=4

    dedup=True は同一症例の重複報告(Task 3 の v_case_dedup)を代表症例のみに
    畳んだ母集団で計算する感度分析用。重複キーが被疑薬成分に基づくため、
    involvement='被疑薬' のときのみ使用でき、それ以外は ValueError。
    """
    population = _population(dedup, involvement)
    a, b, c, d = _two_by_two(con, drug, event, involvement, population, dedup=dedup)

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
    dedup: bool = False,
) -> list[str]:
    """頻度上位の医薬品(一般名)または有害事象。dedup=True は代表症例のみで集計。

    ランキング用途のため compute_signal/screen_drug のような被疑薬限定ガードは掛けない
    (全関与を対象にする)。dedup=True では母集団が v_case_dedup に切り替わり、
    値も正規化名(v_case_drug_norm / v_case_event_norm)で集計する。これにより
    返る名前をそのまま compute_signal(dedup=True) に渡すと照合が揃う(F2 対策)。
    非 dedup 側の v_case JOIN は挟まない(頻度順位に DEMO 非掲載除外は影響しないため)。
    """
    pop_join = "JOIN v_case_dedup USING (case_id)" if dedup else ""
    if target == "drug":
        src = "v_case_drug_norm" if dedup else "v_case_drug"
        sql = f"""
            SELECT drug AS name FROM {src} {pop_join}
            GROUP BY drug ORDER BY COUNT(DISTINCT case_id) DESC LIMIT ?
        """
    elif target == "event":
        src = "v_case_event_norm" if dedup else "v_case_event"
        sql = f"""
            SELECT event AS name FROM {src} {pop_join}
            GROUP BY event ORDER BY COUNT(DISTINCT case_id) DESC LIMIT ?
        """
    else:
        raise ValueError("target は 'drug' か 'event' を指定してください")
    return con.execute(sql, [limit]).pl()["name"].to_list()


def dup_groups(con: duckdb.DuckDBPyConnection, min_size: int = 2) -> pl.DataFrame:
    """サイズ min_size 以上の重複グループを返す(誤統合の目視点検用)。

    JADER にはナラティブや gold standard が無いため精度は数値化できない。
    Kiguba 2024 が推奨する手動確認(spot-check)の入口として使う。
    """
    return con.execute(
        """
        SELECT dup_group_id, COUNT(*) AS n, list(case_id) AS case_ids
        FROM case_dupgroup
        GROUP BY dup_group_id HAVING COUNT(*) >= ?
        ORDER BY n DESC, dup_group_id
        """,
        [min_size],
    ).pl()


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
    dedup: bool = False,
) -> pl.DataFrame:
    """1 つの医薬品について、共起する有害事象の 2x2 を一括構築し ROR/PRR を計算。

    2x2 を SQL で全事象ぶん一度に作り、統計量は polars でベクトル計算する。
    戻り値は ROR 降順に並んだ polars DataFrame。

    母集団は compute_signal と同じく既定で v_case(DEMO 由来)。DRUG/REAC 側にしか
    現れない識別番号を除外しないと d が負になりうるため、必ず母集団ビューと突合する。

    dedup=True は同一症例の重複報告(Task 3 の v_case_dedup)を代表症例のみに
    畳んだ母集団で計算する感度分析用。重複キーが被疑薬成分に基づくため、
    involvement='被疑薬' のときのみ使用でき、それ以外は ValueError(compute_signal と同じ)。
    """
    population = _population(dedup, involvement)
    # dedup 母集団では正規化名で照合(compute_signal / dedup キーと揃える。F2 対策)。
    drug_tbl = "v_case_drug_norm" if dedup else "v_case_drug"
    event_tbl = "v_case_event_norm" if dedup else "v_case_event"
    if dedup:
        drug = _normalize(drug)

    inv_clause = ""
    dcase_params: list = [drug]
    if involvement:
        inv_clause = "AND cd.involvement = ?"
        dcase_params = [drug, involvement]

    n_total = con.execute(f"SELECT COUNT(*) FROM {population}").fetchone()[0]
    drug_total = con.execute(
        f"""
        SELECT COUNT(DISTINCT cd.case_id)
        FROM {drug_tbl} cd JOIN {population} USING (case_id)
        WHERE cd.drug = ? {inv_clause}
        """,
        dcase_params,
    ).fetchone()[0]

    # 事象ごとに n_event(事象を持つ症例数)と a(そのうち当該薬の症例数)
    sql = f"""
        WITH dcases AS (
            SELECT DISTINCT cd.case_id
            FROM {drug_tbl} cd JOIN {population} USING (case_id)
            WHERE cd.drug = ? {inv_clause}
        ),
        ecases AS (
            SELECT DISTINCT ce.case_id, ce.event
            FROM {event_tbl} ce JOIN {population} USING (case_id)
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
