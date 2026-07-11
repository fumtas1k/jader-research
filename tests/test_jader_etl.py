"""jader_etl のテスト。

合成 JADER データ(cp932・全角括弧の列名)で ETL からシグナル検出までを検証する。
意図的な罠として、DEMO に存在しない識別番号を DRUG/REAC に混入させ、
2x2 の母集団が常に v_case(DEMO 由来)に揃うことを確認する。
"""

import csv
import zipfile
from pathlib import Path

import pytest

from src import jader_etl as etl

CASES = [f"C{i:03d}" for i in range(1, 101)]


def _write_cp932(path: Path, rows: list[list[str]]) -> None:
    with open(path, "w", encoding="cp932", newline="") as f:
        csv.writer(f).writerows(rows)


def make_fixture_csvs(out_dir: Path, with_report_count: bool = True) -> None:
    """症例100件の合成データ。薬A×事象E で a=10, b=10, c=5, d=75 になるよう設計。

    with_report_count=True では「報告回数」列を付け、追加報告で上書きされた
    古い版(C001 の旧属性 / C002 の薬C / C003 の事象G)を混入させる。
    最新報告の絞り込みが効いていれば 2x2 の期待値は変わらない。
    """
    demo = [["識別番号", "報告回数", "性別", "年齢"]]
    demo += [[c, "1", "男性", "60歳代"] for c in CASES]
    demo.append(["C001", "2", "女性", "60歳代"])  # 追加報告(最新)。属性が更新されている

    drug = [["識別番号", "報告回数", "医薬品(一般名)", "医薬品(販売名)", "医薬品の関与"]]
    for c in CASES[:20]:
        rep = "2" if c == "C002" else "1"
        drug.append([c, rep, "薬A", "薬Aブランド", "被疑薬"])
    drug += [[c, "1", "薬B", "薬Bブランド", "併用薬"] for c in CASES[20:40]]
    drug.append(["C001", "1", "薬A", "薬Aブランド", "被疑薬"])  # 完全重複(累積配布の再現)
    drug.append(["C002", "1", "薬C", "薬Cブランド", "被疑薬"])  # 旧報告のみの薬(除外されるべき)
    drug.append(["X998", "1", "薬A", "薬Aブランド", "被疑薬"])  # DEMO に存在しない症例

    reac = [["識別番号", "報告回数", "有害事象", "転帰"]]
    for c in CASES[:10]:  # 薬A使用者のうち10例
        rep = "2" if c == "C003" else "1"
        reac.append([c, rep, "事象E", "回復"])
    reac += [[c, "1", "事象E", "回復"] for c in CASES[40:45]]  # 非使用者5例
    reac += [[c, "1", "事象F", "回復"] for c in CASES[50:60]]
    reac.append(["C003", "1", "事象G", "回復"])  # 旧報告のみの事象(除外されるべき)
    reac.append(["X999", "1", "事象E", "回復"])  # DEMO に存在しない症例

    hist = [["識別番号", "原疾患等"]] + [[c, "高血圧"] for c in CASES[:5]]

    if not with_report_count:
        demo = [row[:1] + row[2:] for row in demo]
        drug = [row[:1] + row[2:] for row in drug]
        reac = [row[:1] + row[2:] for row in reac]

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


# --- 列名解決 -------------------------------------------------------------------
def test_resolve_column_normalizes_width():
    # 全角括弧の実列名を半角括弧の候補で解決できる
    cols = ["識別番号", "医薬品(一般名)", "医薬品の関与"]
    assert etl.resolve_column(cols, ["医薬品(一般名)"]) == "医薬品(一般名)"


def test_resolve_column_partial_match():
    assert etl.resolve_column(["医薬品(一般名)"], ["一般名"]) == "医薬品(一般名)"


def test_resolve_column_missing_returns_none():
    assert etl.resolve_column(["識別番号"], ["有害事象"]) is None


# --- ETL ------------------------------------------------------------------------
def test_build_counts(con):
    # DEMO に無い X998/X999 は母集団に入らない
    assert con.execute("SELECT COUNT(*) FROM v_case").fetchone()[0] == 100
    assert con.execute("SELECT COUNT(DISTINCT drug) FROM v_case_drug").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(DISTINCT event) FROM v_case_event").fetchone()[0] == 2


def test_demo_latest_keeps_one_latest_row_per_case(con):
    # v_demo_latest は症例ごとに 1 行、かつ最新の報告回数の属性を持つ
    assert con.execute("SELECT COUNT(*) FROM v_demo_latest").fetchone()[0] == 100
    sex = con.execute(
        'SELECT "性別" FROM v_demo_latest WHERE "識別番号" = \'C001\''
    ).fetchone()[0]
    assert sex == "女性"  # 報告回数 2(最新)の属性が採用される


def test_superseded_report_rows_excluded(con):
    # 旧報告にしか無い薬・事象は解析ビューに現れない
    drugs = con.execute("SELECT DISTINCT drug FROM v_case_drug ORDER BY drug").pl()
    assert "薬C" not in drugs["drug"].to_list()
    events = con.execute("SELECT DISTINCT event FROM v_case_event ORDER BY event").pl()
    assert "事象G" not in events["event"].to_list()
    # 最新報告側の行は残る
    assert (
        con.execute(
            "SELECT COUNT(*) FROM v_case_drug WHERE case_id = 'C002' AND drug = '薬A'"
        ).fetchone()[0]
        == 1
    )
    assert (
        con.execute(
            "SELECT COUNT(*) FROM v_case_event WHERE case_id = 'C003' AND event = '事象E'"
        ).fetchone()[0]
        == 1
    )


def test_build_without_report_count_column(tmp_path):
    # 報告回数列が無い配布版でも従来挙動で構築できる
    d = tmp_path / "csvs"
    d.mkdir()
    make_fixture_csvs(d, with_report_count=False)
    db = tmp_path / "jader.duckdb"
    etl.build_database(d, db)
    with etl.connect(db) as c:
        assert c.execute("SELECT COUNT(*) FROM v_case").fetchone()[0] == 100
        assert c.execute("SELECT COUNT(*) FROM v_demo_latest").fetchone()[0] == 100
        res = etl.compute_signal(c, "薬A", "事象E", "被疑薬")
        assert res.a == 10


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


def test_top_values(con):
    assert etl.top_values(con, "drug", 5) == ["薬A", "薬B"]
    assert etl.top_values(con, "event", 5)[0] == "事象E"
    with pytest.raises(ValueError):
        etl.top_values(con, "banana")
