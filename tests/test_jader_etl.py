"""jader_etl のテスト。

合成 JADER データ(cp932・全角括弧の列名)で ETL からシグナル検出までを検証する。
意図的な罠として、DEMO に存在しない識別番号を DRUG/REAC に混入させ、
2x2 の母集団が常に v_case(DEMO 由来)に揃うことを確認する。
"""

import csv
import zipfile
from pathlib import Path

import polars as pl
import pytest

from src import jader_etl as etl

CASES = [f"C{i:03d}" for i in range(1, 101)]


def _write_cp932(path: Path, rows: list[list[str]]) -> None:
    with open(path, "w", encoding="cp932", newline="") as f:
        csv.writer(f).writerows(rows)


def make_fixture_csvs(out_dir: Path) -> None:
    """症例100件の合成データ。薬A×事象E で a=10, b=10, c=5, d=75 になるよう設計。

    実データに合わせ「報告回数」列も持たせる(解析では使わないが、余分な列があっても
    取り込めることの確認を兼ねる)。完全重複行や DEMO 非掲載の識別番号を混入させ、
    distinct 集計で症例単位に正規化されることを検証する。
    """
    demo = [["識別番号", "報告回数", "性別", "年齢"]]
    demo += [[c, "1", "男性", "60歳代"] for c in CASES]

    drug = [["識別番号", "報告回数", "医薬品(一般名)", "医薬品(販売名)", "医薬品の関与"]]
    drug += [[c, "1", "薬A", "薬Aブランド", "被疑薬"] for c in CASES[:20]]
    drug += [[c, "1", "薬B", "薬Bブランド", "併用薬"] for c in CASES[20:40]]
    drug.append(["C001", "1", "薬A", "薬Aブランド", "被疑薬"])  # 完全重複(累積配布の再現)
    drug.append(["X998", "1", "薬A", "薬Aブランド", "被疑薬"])  # DEMO に存在しない症例

    reac = [["識別番号", "報告回数", "有害事象", "転帰"]]
    reac += [[c, "1", "事象E", "回復"] for c in CASES[:10]]  # 薬A使用者のうち10例
    reac += [[c, "1", "事象E", "回復"] for c in CASES[40:45]]  # 非使用者5例
    reac += [[c, "1", "事象F", "回復"] for c in CASES[50:60]]
    reac.append(["X999", "1", "事象E", "回復"])  # DEMO に存在しない症例

    hist = [["識別番号", "原疾患等"]] + [[c, "高血圧"] for c in CASES[:5]]

    _write_cp932(out_dir / "demo202601.csv", demo)
    _write_cp932(out_dir / "drug202601.csv", drug)
    _write_cp932(out_dir / "reac202601.csv", reac)
    _write_cp932(out_dir / "hist202601.csv", hist)


@pytest.fixture(scope="module")
def fixture_dir(tmp_path_factory) -> Path:
    d = tmp_path_factory.mktemp("jader_csvs")
    make_fixture_csvs(d)
    return d


@pytest.fixture(scope="module")
def db_path(tmp_path_factory, fixture_dir) -> Path:
    """ZIP 経由で DB を構築(ZIP 展開パスも同時に検証)。"""
    zip_path = tmp_path_factory.mktemp("jader_zip") / "jader.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for p in fixture_dir.glob("*.csv"):
            zf.write(p, p.name)
    db = tmp_path_factory.mktemp("jader_db") / "jader.duckdb"
    etl.build_database(zip_path, db)
    return db


@pytest.fixture(scope="module")
def con(db_path):
    con = etl.connect(db_path)
    yield con
    con.close()


def make_dedup_fixture_csvs(out_dir: Path) -> None:
    """重複排除の決定論ルールを検証する合成データ(補助列あり)。"""
    demo = [["識別番号", "報告回数", "性別", "年齢", "体重", "報告年度・四半期"]]

    def drow(cid, sex, age, wt, period):
        return [cid, "1", sex, age, wt, period]

    demo += [
        drow("D001", "男性", "60歳代", "", "2020・第一"),
        drow("D002", "男性", "60歳代", "60kg", "2020・第二"),  # 非空多い→代表
        drow("D010", "女性", "40歳代", "", "2020・第一"),
        drow("D011", "女性", "40歳代", "", "2020・第一"),
        drow("D012", "女性", "40歳代", "", "2020・第一"),
        drow("D020", "男性", "50歳代", "", "2020・第一"),
        drow("D021", "男性", "50歳代", "", "2020・第一"),
        drow("D030", "男性", "30歳代", "", "2020・第一"),
        drow("D031", "男性", "30歳代", "", "2020・第一"),
        drow("D040", "不明", "60歳代", "", "2020・第一"),
        drow("D041", "不明", "60歳代", "", "2020・第一"),
        drow("D050", "男性", "20歳代", "", "2020・第一"),
        drow("D051", "男性", "20歳代", "", "2020・第一"),
    ]
    drug = [["識別番号", "報告回数", "医薬品(一般名)", "医薬品(販売名)", "医薬品の関与"]]

    def grow(cid, name, inv):
        return [cid, "1", name, name + "錠", inv]

    drug += [
        grow("D001", "薬A", "被疑薬"), grow("D001", "薬X", "併用薬"),
        grow("D002", "薬A", "被疑薬"),
        grow("D010", "薬B", "被疑薬"), grow("D011", "薬B", "被疑薬"), grow("D012", "薬B", "被疑薬"),
        grow("D020", "薬C", "被疑薬"), grow("D021", "薬C", "被疑薬"),
        grow("D030", "薬D", "被疑薬"), grow("D031", "薬D", "被疑薬"),
        grow("D040", "薬E", "被疑薬"), grow("D041", "薬E", "被疑薬"),
        grow("D050", "薬F", "被疑薬"),
        grow("D051", "薬F", "被疑薬"),
        grow("X900", "薬A", "被疑薬"),  # DEMO 非掲載トラップ
    ]
    reac = [["識別番号", "報告回数", "有害事象", "転帰", "有害事象の発現日"]]

    def rrow(cid, ev, onset):
        return [cid, "1", ev, "回復", onset]

    reac += [
        rrow("D001", "事象E", "20200101"), rrow("D002", "事象E", "20200101"),
        rrow("D010", "事象F", "20200202"), rrow("D011", "事象F", "20200202"),
        rrow("D012", "事象F", "20200202"),
        rrow("D020", "事象G", "20200303"), rrow("D021", "事象G", "20200304"),
        rrow("D030", "事象H", "202003"), rrow("D031", "事象H", "202003"),
        rrow("D040", "事象I", "20200505"), rrow("D041", "事象I", "20200505"),
        rrow("D050", "事象J", "20200230"),
        rrow("D051", "事象J", "20200230"),
        rrow("X900", "事象E", "20200101"),  # DEMO 非掲載トラップ
    ]
    hist = [["識別番号", "原疾患等"], ["D001", "高血圧"]]
    _write_cp932(out_dir / "demo202601.csv", demo)
    _write_cp932(out_dir / "drug202601.csv", drug)
    _write_cp932(out_dir / "reac202601.csv", reac)
    _write_cp932(out_dir / "hist202601.csv", hist)


@pytest.fixture(scope="module")
def dedup_con(tmp_path_factory):
    d = tmp_path_factory.mktemp("dedup_csvs")
    make_dedup_fixture_csvs(d)
    db = tmp_path_factory.mktemp("dedup_db") / "jader.duckdb"
    etl.build_database(d, db)
    con = etl.connect(db)
    yield con
    con.close()


def _group_of(con, case_id):
    return con.execute(
        "SELECT dup_group_id FROM case_dupgroup WHERE case_id = ?", [case_id]
    ).fetchone()[0]


# --- 列名解決 -------------------------------------------------------------------
def test_resolve_column_normalizes_width():
    # 全角括弧の実列名を半角括弧の候補で解決できる
    cols = ["識別番号", "医薬品(一般名)", "医薬品の関与"]
    assert etl.resolve_column(cols, ["医薬品(一般名)"]) == "医薬品(一般名)"


def test_resolve_column_partial_match():
    assert etl.resolve_column(["医薬品(一般名)"], ["一般名"]) == "医薬品(一般名)"


def test_resolve_column_missing_returns_none():
    assert etl.resolve_column(["識別番号"], ["有害事象"]) is None


def test_resolve_dedup_aux_columns():
    demo = ["識別番号", "報告回数", "性別", "年齢", "報告年度・四半期"]
    reac = ["識別番号", "有害事象", "有害事象の発現日"]
    assert etl.resolve_column(demo, etl.COLUMN_CANDIDATES["sex"]) == "性別"
    assert etl.resolve_column(demo, etl.COLUMN_CANDIDATES["age"]) == "年齢"
    assert etl.resolve_column(demo, etl.COLUMN_CANDIDATES["report_period"]) == "報告年度・四半期"
    assert etl.resolve_column(reac, etl.COLUMN_CANDIDATES["onset_date"]) == "有害事象の発現日"
    # 無い場合は None(hard-fail しない)
    assert etl.resolve_column(["識別番号"], etl.COLUMN_CANDIDATES["onset_date"]) is None


# --- ETL ------------------------------------------------------------------------
def test_build_counts(con):
    # DEMO に無い X998/X999 は母集団に入らない
    assert con.execute("SELECT COUNT(*) FROM v_case").fetchone()[0] == 100
    assert con.execute("SELECT COUNT(DISTINCT drug) FROM v_case_drug").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(DISTINCT event) FROM v_case_event").fetchone()[0] == 2


def test_complete_duplicate_rows_collapsed(con):
    # 完全重複行(C001 の薬A が 2 行)は distinct で 1 症例に集約される
    assert (
        con.execute(
            "SELECT COUNT(*) FROM v_case_drug WHERE case_id = 'C001' AND drug = '薬A'"
        ).fetchone()[0]
        == 1
    )


def test_build_from_folder(tmp_path, fixture_dir):
    # ZIP でなく展開済みフォルダでも構築できる
    db = tmp_path / "jader.duckdb"
    etl.build_database(fixture_dir, db)
    with etl.connect(db) as c:
        assert c.execute("SELECT COUNT(*) FROM v_case").fetchone()[0] == 100


def test_split_files_are_concatenated(tmp_path, fixture_dir):
    # 1 テーブルが複数 CSV に分割された配布形式(drugCCYYMM-n)でも全行が取り込まれる
    d = tmp_path / "csvs"
    d.mkdir()
    for p in fixture_dir.glob("*.csv"):
        if not p.name.startswith("drug"):
            (d / p.name).write_bytes(p.read_bytes())
    with open(fixture_dir / "drug202601.csv", encoding="cp932", newline="") as f:
        rows = list(csv.reader(f))
    header, body = rows[0], rows[1:]
    _write_cp932(d / "drug202601-1.csv", [header] + body[:10])
    _write_cp932(d / "drug202601-2.csv", [header] + body[10:])

    db = tmp_path / "jader.duckdb"
    etl.build_database(d, db)
    with etl.connect(db) as c:
        res = etl.compute_signal(c, "薬A", "事象E", "被疑薬")
        assert (res.a, res.b, res.c, res.d) == (10, 10, 5, 75)


def test_split_files_column_mismatch_raises(tmp_path, fixture_dir):
    d = tmp_path / "csvs"
    d.mkdir()
    for p in fixture_dir.glob("*.csv"):
        (d / p.name).write_bytes(p.read_bytes())
    _write_cp932(d / "drug202601-2.csv", [["識別番号", "変な列"], ["C001", "x"]])
    with pytest.raises(ValueError, match="列が一致しません"):
        etl.build_database(d, tmp_path / "x.duckdb")


def test_multiple_zip_inputs(tmp_path, fixture_dir):
    # テーブルごとに ZIP が分かれた配布でも複数指定で構築できる
    z1, z2 = tmp_path / "jader1.zip", tmp_path / "jader2.zip"
    with zipfile.ZipFile(z1, "w") as zf:
        zf.write(fixture_dir / "demo202601.csv", "demo202601.csv")
        zf.write(fixture_dir / "drug202601.csv", "drug202601.csv")
    with zipfile.ZipFile(z2, "w") as zf:
        zf.write(fixture_dir / "reac202601.csv", "reac202601.csv")
        zf.write(fixture_dir / "hist202601.csv", "hist202601.csv")
    db = tmp_path / "jader.duckdb"
    etl.build_database([z1, z2], db)
    with etl.connect(db) as c:
        assert c.execute("SELECT COUNT(*) FROM v_case").fetchone()[0] == 100


def test_missing_table_raises(tmp_path):
    d = tmp_path / "csvs"
    d.mkdir()
    _write_cp932(d / "demo202601.csv", [["識別番号"], ["C001"]])
    with pytest.raises(FileNotFoundError, match="drug"):
        etl.build_database(d, tmp_path / "x.duckdb")


def test_empty_csv_raises(tmp_path, fixture_dir):
    d = tmp_path / "csvs"
    d.mkdir()
    for p in fixture_dir.glob("*.csv"):
        (d / p.name).write_bytes(p.read_bytes())
    _write_cp932(d / "demo202601.csv", [["識別番号", "性別", "年齢"]])  # ヘッダのみ
    with pytest.raises(ValueError, match="データ行がありません"):
        etl.build_database(d, tmp_path / "x.duckdb")


# --- シグナル検出 -----------------------------------------------------------------
def test_compute_signal_expected_values(con):
    res = etl.compute_signal(con, "薬A", "事象E", "被疑薬")
    assert (res.a, res.b, res.c, res.d) == (10, 10, 5, 75)
    assert res.ror == pytest.approx(15.0)  # (10*75)/(10*5)
    assert res.prr == pytest.approx(8.0)  # (10/20)/(5/80)
    assert res.chi2 == pytest.approx(24.0196, abs=1e-3)
    assert res.signal_ror and res.signal_prr


def test_compute_signal_zero_cell_returns_none(con):
    # 薬B は事象E と共起しない -> a=0 で統計量は None、シグナルは False
    res = etl.compute_signal(con, "薬B", "事象E", "併用薬")
    assert res.a == 0
    assert res.ror is None and res.prr is None
    assert not res.signal_ror and not res.signal_prr


def test_screen_drug_matches_compute_signal(con):
    # screen_drug と compute_signal は同じ母集団(v_case)で一致する
    df = etl.screen_drug(con, "薬A", "被疑薬", top_n=10)
    row = df.filter(df["event"] == "事象E").to_dicts()[0]
    res = etl.compute_signal(con, "薬A", "事象E", "被疑薬")
    assert (row["a"], row["b"], row["c"], row["d"]) == (res.a, res.b, res.c, res.d)
    assert row["ror"] == pytest.approx(res.ror)
    assert row["prr"] == pytest.approx(res.prr)


def test_screen_drug_no_negative_cells(con):
    for inv in [None, *etl.INVOLVEMENT_VALUES]:
        df = etl.screen_drug(con, "薬A", inv, top_n=10)
        for col in ["a", "b", "c", "d"]:
            assert (df[col] < 0).sum() == 0, f"{col} が負 (involvement={inv})"


def test_screen_drug_dedup_matches_compute_signal(dedup_con):
    # dedup 版でも screen_drug と compute_signal が一致(2系統一致)
    df = etl.screen_drug(dedup_con, "薬A", "被疑薬", top_n=10, min_cases=1, dedup=True)
    row = df.filter(df["event"] == "事象E").to_dicts()[0]
    res = etl.compute_signal(dedup_con, "薬A", "事象E", "被疑薬", min_cases=1, dedup=True)
    assert (row["a"], row["b"], row["c"], row["d"]) == (res.a, res.b, res.c, res.d)


def test_screen_drug_dedup_no_negative_cells(dedup_con):
    # DEMO 非掲載 X900 混入下でも dedup=True で負セルが出ない(参照切替漏れ検出)
    df = etl.screen_drug(dedup_con, "薬A", "被疑薬", top_n=10, min_cases=1, dedup=True)
    for col in ["a", "b", "c", "d"]:
        assert (df[col] < 0).sum() == 0, f"{col} が負"


def test_screen_drug_dedup_requires_suspect(dedup_con):
    with pytest.raises(ValueError, match="被疑薬"):
        etl.screen_drug(dedup_con, "薬A", "併用薬", dedup=True)


def test_top_values(con):
    assert etl.top_values(con, "drug", 5) == ["薬A", "薬B"]
    assert etl.top_values(con, "event", 5)[0] == "事象E"
    with pytest.raises(ValueError):
        etl.top_values(con, "banana")


def test_dup_groups_helper(dedup_con):
    g = etl.dup_groups(dedup_con, min_size=2)
    # サイズ2以上: {D001,D002} と {D010,D011,D012}
    sizes = sorted(g["n"].to_list())
    assert sizes == [2, 3]


def test_top_values_dedup(dedup_con):
    # dedup=True でも drug/event の一覧が取れる(件数は代表のみ)
    drugs = etl.top_values(dedup_con, "drug", 20, dedup=True)
    assert "薬A" in drugs


def test_dedup_views_exist_and_degrade_without_aux(con):
    # 補助列が無い既存フィクスチャでは重複排除は無効化され、代表=全症例
    n_case = con.execute("SELECT COUNT(*) FROM v_case").fetchone()[0]
    n_group = con.execute("SELECT COUNT(*) FROM case_dupgroup").fetchone()[0]
    n_rep = con.execute("SELECT COUNT(*) FROM v_case_dedup").fetchone()[0]
    assert n_group == n_case            # 1 症例 1 行
    assert n_rep == n_case              # degrade: 全員代表(単独グループ)
    # v_case_dedup ⊆ v_case
    leak = con.execute(
        "SELECT COUNT(*) FROM v_case_dedup WHERE case_id NOT IN (SELECT case_id FROM v_case)"
    ).fetchone()[0]
    assert leak == 0
    # グループIDは全てユニーク(単独グループ)
    dup = con.execute(
        "SELECT COUNT(*) FROM "
        "(SELECT dup_group_id FROM case_dupgroup GROUP BY dup_group_id HAVING COUNT(*)>1)"
    ).fetchone()[0]
    assert dup == 0


def test_dedup_pair_merged(dedup_con):
    # D001/D002 は同一キー → 同一グループ、代表は非空列数の多い D002
    assert _group_of(dedup_con, "D001") == _group_of(dedup_con, "D002")
    rep = dedup_con.execute(
        "SELECT case_id FROM v_case_dedup WHERE case_id IN ('D001','D002')"
    ).fetchall()
    assert rep == [("D002",)]


def test_dedup_triple_merged(dedup_con):
    g = {_group_of(dedup_con, c) for c in ["D010", "D011", "D012"]}
    assert len(g) == 1  # 3 件が 1 グループ
    n_rep = dedup_con.execute(
        "SELECT COUNT(*) FROM v_case_dedup WHERE case_id IN ('D010','D011','D012')"
    ).fetchone()[0]
    assert n_rep == 1


def test_dedup_sensitivity_compute_signal(dedup_con):
    # 薬A×事象E: D001,D002 が同一被疑薬・同一事象。dedup で a が 2→1 に減る
    raw = etl.compute_signal(dedup_con, "薬A", "事象E", "被疑薬", min_cases=1)
    ded = etl.compute_signal(dedup_con, "薬A", "事象E", "被疑薬", min_cases=1, dedup=True)
    assert raw.a == 2
    assert ded.a == 1  # 重複が 1 件に畳まれる


def test_dedup_requires_suspect_involvement(dedup_con):
    with pytest.raises(ValueError, match="被疑薬"):
        etl.compute_signal(dedup_con, "薬A", "事象E", "併用薬", dedup=True)
    with pytest.raises(ValueError, match="被疑薬"):
        etl.compute_signal(dedup_con, "薬A", "事象E", None, dedup=True)


def test_dedup_false_is_backward_compatible(con):
    # 既存フィクスチャで dedup=False が従来値と一致
    res = etl.compute_signal(con, "薬A", "事象E", "被疑薬")
    assert (res.a, res.b, res.c, res.d) == (10, 10, 5, 75)


def test_dedup_true_equals_false_when_degraded(con):
    # 補助列が無い(degrade)DB では v_case_dedup == v_case なので、
    # dedup=True(被疑薬)と dedup=False は同一の 2x2 を返す
    raw = etl.compute_signal(con, "薬A", "事象E", "被疑薬")
    ded = etl.compute_signal(con, "薬A", "事象E", "被疑薬", dedup=True)
    assert (ded.a, ded.b, ded.c, ded.d) == (raw.a, raw.b, raw.c, raw.d) == (10, 10, 5, 75)


def test_dedup_not_merged_cases(dedup_con):
    # 日付違い / 6桁 / 性別不明 / 無効暦日 はいずれも統合されない
    assert _group_of(dedup_con, "D020") != _group_of(dedup_con, "D021")  # 1日違い
    assert _group_of(dedup_con, "D030") != _group_of(dedup_con, "D031")  # 6桁
    assert _group_of(dedup_con, "D040") != _group_of(dedup_con, "D041")  # 性別不明
    # D050/D051 は同一キーだが発現日が無効暦日(20200230)→ 統合されない
    assert _group_of(dedup_con, "D050") != _group_of(dedup_con, "D051")
    # D050(無効暦日)は単独
    n = dedup_con.execute(
        "SELECT COUNT(*) FROM case_dupgroup WHERE dup_group_id = "
        "(SELECT dup_group_id FROM case_dupgroup WHERE case_id='D050')"
    ).fetchone()[0]
    assert n == 1


def test_normalize_onset_valid_and_invalid():
    assert etl.normalize_onset("20200101") == "20200101"
    assert etl.normalize_onset(" 20200101 ") == "20200101"  # 前後空白は許容
    assert etl.normalize_onset("20200230") is None  # 無効暦日(2月30日)
    assert etl.normalize_onset("202001") is None     # 6桁(月まで)
    assert etl.normalize_onset("2020") is None       # 年のみ
    assert etl.normalize_onset("2020010") is None     # 7桁
    assert etl.normalize_onset("2020-01-01") is None # 区切り入りは非対象
    assert etl.normalize_onset("") is None
    assert etl.normalize_onset(None) is None


def test_representative_is_order_independent(tmp_path):
    import csv as _csv

    def _read(p):
        with open(p, encoding="cp932", newline="") as f:
            return list(_csv.reader(f))

    d1 = tmp_path / "a"
    d1.mkdir()
    make_dedup_fixture_csvs(d1)
    d2 = tmp_path / "b"
    d2.mkdir()
    make_dedup_fixture_csvs(d2)
    # d2 の demo/drug/reac のデータ行を逆順に
    for name in ["demo202601.csv", "drug202601.csv", "reac202601.csv"]:
        rows = _read(d1 / name)
        header, body = rows[0], rows[1:]
        _write_cp932(d2 / name, [header] + list(reversed(body)))

    db1 = tmp_path / "1.duckdb"
    etl.build_database(d1, db1)
    db2 = tmp_path / "2.duckdb"
    etl.build_database(d2, db2)
    with etl.connect(db1) as c1, etl.connect(db2) as c2:
        rep1 = set(r[0] for r in c1.execute("SELECT case_id FROM v_case_dedup").fetchall())
        rep2 = set(r[0] for r in c2.execute("SELECT case_id FROM v_case_dedup").fetchall())
        assert rep1 == rep2
        # D001/D002 グループの代表は非空列数の多い D002 で固定
        assert "D002" in rep1 and "D001" not in rep1


def test_demo_duplicate_case_rows_are_order_independent(tmp_path):
    """demo に同一識別番号が別版で複数行あっても、読込順で dedup 結果が変わらない。

    累積配布では demo に同一識別番号の属性更新版が入りうる。決定的に1行選ばないと
    採用される性別次第で D001 が D002 と統合されたりされなかったりする(再現性欠陥)。
    """
    import csv as _csv

    def _read(p):
        with open(p, encoding="cp932", newline="") as f:
            return list(_csv.reader(f))

    def _build(order: str) -> Path:
        d = tmp_path / order
        d.mkdir()
        make_dedup_fixture_csvs(d)
        rows = _read(d / "demo202601.csv")
        header, body = rows[0], rows[1:]
        # D001 の別版: 性別違い(女性)・より完全(体重あり)・新しい四半期。
        # 決定的選択なら常にこの新版が採られ、D001 のキーは D002(男性)と別になる。
        newer = ["D001", "1", "女性", "60歳代", "60kg", "2020・第四"]
        idx = next(i for i, r in enumerate(body) if r[0] == "D001")
        pair = [newer, body[idx]] if order == "new_first" else [body[idx], newer]
        body = body[:idx] + pair + body[idx + 1 :]
        _write_cp932(d / "demo202601.csv", [header] + body)
        db = d / "j.duckdb"
        etl.build_database(d, db)
        return db

    with etl.connect(_build("new_first")) as ca, etl.connect(_build("old_first")) as cb:
        sql_grp = "SELECT case_id, dup_group_id FROM case_dupgroup"
        grp_a = {r[0]: r[1] for r in ca.execute(sql_grp).fetchall()}
        grp_b = {r[0]: r[1] for r in cb.execute(sql_grp).fetchall()}
        rep_a = {r[0] for r in ca.execute("SELECT case_id FROM v_case_dedup").fetchall()}
        rep_b = {r[0] for r in cb.execute("SELECT case_id FROM v_case_dedup").fetchall()}
        # 代表集合も「D001 と D002 が同一グループか」も読込順に依らず一致
        assert rep_a == rep_b
        assert (grp_a["D001"] == grp_a["D002"]) == (grp_b["D001"] == grp_b["D002"])
        # 決定的選択では新版(女性)が採られ、D001 は D002 と別グループ
        assert grp_a["D001"] != grp_a["D002"]


def test_normalize_scalar_matches_expr():
    """スカラー _normalize と polars 式 _normalize_value_expr が一致すること。

    dedup キーの束ね方(polars 式)と照合クエリの正規化(スカラー)が食い違うと
    F2 が再燃する。両実装の一致を明示的に固定する。
    """
    samples = [
        "薬A", "薬Ａ", "薬 A", "ＡＢＣ", "ｱ", "ﾊﾞ", "  x  ", "（）", "薬\tA", "ｶﾌﾟｾﾙ",
        # C0 情報区切り制御文字(U+001C–U+001F)。Python str.strip と polars
        # str.strip_chars の既定空白集合が食い違うクラス(F7)。両者一致を明示的に固定。
        "\x1f薬A", "薬A\x1c", "\x1e 薬A \x1d", "\x00薬A\x1f",
    ]
    got_expr = (
        pl.DataFrame({"v": samples})
        .with_columns(etl._normalize_value_expr("v"))["v"]
        .to_list()
    )
    got_scalar = [etl._normalize(s) for s in samples]
    assert got_expr == got_scalar


def make_variant_fixture_csvs(out_dir: Path) -> None:
    """全角/半角の表記ゆれで統合される症例を含む合成データ(F2 用)。

    D001(半角「薬A」)と D002(全角「薬Ａ」)は正規化キーが一致して統合され、
    体重ありの D002 が代表に選ばれる。dedup=True の 2×2 が D002 の被疑薬を
    生値「薬Ａ」でなく正規化「薬A」で照合しないと、代表が母集団から脱落する。
    """
    demo = [["識別番号", "報告回数", "性別", "年齢", "体重", "報告年度・四半期"]]
    demo += [
        ["D001", "1", "男性", "60歳代", "", "2020・第一"],
        ["D002", "1", "男性", "60歳代", "60kg", "2020・第一"],  # 体重あり→代表
        ["D010", "1", "女性", "40歳代", "", "2020・第一"],
        ["D011", "1", "女性", "40歳代", "", "2020・第一"],
    ]
    drug = [["識別番号", "報告回数", "医薬品(一般名)", "医薬品(販売名)", "医薬品の関与"]]
    drug += [
        ["D001", "1", "薬A", "薬A錠", "被疑薬"],  # 半角
        ["D002", "1", "薬Ａ", "薬Ａ錠", "被疑薬"],  # 全角(正規化で 薬A に一致)
        ["D010", "1", "薬B", "薬B錠", "被疑薬"],
        ["D011", "1", "薬B", "薬B錠", "被疑薬"],
    ]
    reac = [["識別番号", "報告回数", "有害事象", "転帰", "有害事象の発現日"]]
    reac += [
        ["D001", "1", "事象X", "回復", "20200101"],
        ["D002", "1", "事象X", "回復", "20200101"],
        ["D010", "1", "事象Y", "回復", "20200202"],
        ["D011", "1", "事象Y", "回復", "20200202"],
    ]
    hist = [["識別番号", "原疾患等"], ["D001", "高血圧"]]
    _write_cp932(out_dir / "demo202601.csv", demo)
    _write_cp932(out_dir / "drug202601.csv", drug)
    _write_cp932(out_dir / "reac202601.csv", reac)
    _write_cp932(out_dir / "hist202601.csv", hist)


@pytest.fixture(scope="module")
def variant_con(tmp_path_factory):
    d = tmp_path_factory.mktemp("variant_csvs")
    make_variant_fixture_csvs(d)
    db = tmp_path_factory.mktemp("variant_db") / "jader.duckdb"
    etl.build_database(d, db)
    con = etl.connect(db)
    yield con
    con.close()


def test_dedup_normalized_matching_no_case_dropout(variant_con):
    """F2: 表記ゆれで統合された代表症例が dedup=True の 2×2 から脱落しない。"""
    # D001(半角)と D002(全角)は統合され、代表は D002(全角の生値を持つ)。
    assert _group_of(variant_con, "D001") == _group_of(variant_con, "D002")
    reps = {r[0] for r in variant_con.execute("SELECT case_id FROM v_case_dedup").fetchall()}
    assert "D002" in reps and "D001" not in reps

    # 半角「薬A」で照会しても、正規化照合により全角生値の代表 D002 が数えられる。
    res = etl.compute_signal(
        variant_con, "薬A", "事象X", involvement="被疑薬", min_cases=1, dedup=True
    )
    assert res.a == 1  # 修正前は生値照合で D002 が外れ a=0 になる

    # screen_drug(ベクトル化系統)でも同じく脱落しない
    sdf = etl.screen_drug(variant_con, "薬A", involvement="被疑薬", min_cases=1, dedup=True)
    row = sdf.filter(pl.col("event") == "事象X")
    assert row.height == 1 and row["a"][0] == 1


def test_top_values_dedup_returns_normalized_names(variant_con):
    """top_values(dedup=True) は正規化名を返す(全角生値を露出しない)。"""
    drugs = etl.top_values(variant_con, "drug", dedup=True)
    assert "薬A" in drugs  # 正規化名
    assert "薬Ａ" not in drugs  # 全角生値は出さない
