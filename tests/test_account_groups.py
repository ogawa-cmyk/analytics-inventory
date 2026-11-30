"""GA4アカウント単位の自動グループのテスト。

守りたいのは、**手で割り当てなくてもクライアント別と同じ見方ができる**こと。

クライアント機能（clients.py）は469件のチェックボックスから手で選ぶ作りで、
一度も使われていなかった。GA4のアカウント名が実質クライアント名になっている
ので、そこから自動で作る。

実行: リポジトリルートで `python -m pytest`
"""
import account_groups as ag


def _p(pid, account="株式会社テスト", aid="100", score=80, grade="B",
       email="a@example.com", **extra):
    d = {"property_id": pid, "account_display_name": account, "account_id": aid,
         "health_score": score, "health_grade": grade, "auth_email": email}
    d.update(extra)
    return d


def _inv(props):
    return {"properties": props}


# ============================================================
#  グループの作られ方
# ============================================================

def test_groups_by_account():
    inv = _inv([_p("1", "A社", "10"), _p("2", "A社", "10"), _p("3", "B社", "20")])
    groups = ag.build(inv)
    assert {g["name"] for g in groups} == {"A社", "B社"}
    a = next(g for g in groups if g["name"] == "A社")
    assert a["ga4"]["n"] == 2


def test_same_name_different_account_id_stays_separate():
    """同名でもアカウントIDが違えば別グループ（IDが正）。"""
    inv = _inv([_p("1", "共通", "10"), _p("2", "共通", "20")])
    assert len(ag.build(inv)) == 2


def test_missing_account_id_falls_back_to_name():
    """IDが無い古いデータでも、名前ごとに分かれる（全部ひとまとめにしない）。"""
    inv = _inv([_p("1", "A社", ""), _p("2", "B社", "")])
    assert len(ag.build(inv)) == 2


def test_missing_account_name_is_labeled():
    inv = _inv([_p("1", "", "")])
    assert ag.build(inv)[0]["name"] == "(アカウント名なし)"


def test_auth_emails_are_collected_without_duplicates():
    inv = _inv([_p("1", "A社", "10", email="x@example.com"),
                _p("2", "A社", "10", email="x@example.com"),
                _p("3", "A社", "10", email="y@example.com")])
    assert ag.build(inv)[0]["auth_emails"] == ["x@example.com", "y@example.com"]


# ============================================================
#  集計（clients.summarize と同じ数え方であること）
# ============================================================

def test_average_score():
    inv = _inv([_p("1", score=60), _p("2", score=80)])
    assert ag.build(inv)[0]["ga4"]["avg"] == 70.0


def test_bad_counts_grade_d_f_and_error_alert():
    inv = _inv([_p("1", grade="D"), _p("2", grade="F"),
                _p("3", grade="A", has_error_alert=True), _p("4", grade="A")])
    assert ag.build(inv)[0]["ga4"]["bad"] == 3


def test_excluded_property_is_not_counted_as_bad():
    """監視対象外にしたものを要対応に数えない（除外の意味がなくなる）。"""
    inv = _inv([_p("1", grade="F", ann_excluded=True), _p("2", grade="F")])
    assert ag.build(inv)[0]["ga4"]["bad"] == 1


# ============================================================
#  GTMの紐付け（crossref 経由）
# ============================================================

def test_containers_linked_via_crossref():
    inv = _inv([_p("1"), _p("2")])
    cross = {"property_to_containers": {
        "1": [{"container_id": "C1", "name": "コンテナ1"}],
        "2": [{"container_id": "C2", "name": "コンテナ2"}]}}
    g = ag.build(inv, cross)[0]
    assert g["gtm"]["n"] == 2


def test_same_container_linked_to_two_properties_counted_once():
    """1コンテナが複数プロパティに紐づいても二重に数えない。"""
    inv = _inv([_p("1"), _p("2")])
    cross = {"property_to_containers": {
        "1": [{"container_id": "C1", "name": "共通"}],
        "2": [{"container_id": "C1", "name": "共通"}]}}
    assert ag.build(inv, cross)[0]["gtm"]["n"] == 1


def test_works_without_crossref():
    """crossref を渡さなくてもGA4だけで成立する。"""
    g = ag.build(_inv([_p("1")]))[0]
    assert g["ga4"]["n"] == 1 and g["gtm"]["n"] == 0


# ============================================================
#  並び順 — 放っておけないものを上に
# ============================================================

def test_sorted_by_bad_then_size():
    inv = _inv([_p("1", "小さい", "10"),
                _p("2", "大きい", "20"), _p("3", "大きい", "20"),
                _p("4", "問題あり", "30", grade="F")])
    names = [g["name"] for g in ag.build(inv)]
    assert names[0] == "問題あり"   # 要対応が最優先
    assert names[1] == "大きい"     # 次に規模


# ============================================================
#  壊れた入力
# ============================================================

def test_handles_garbage():
    assert ag.build(None) == []
    assert ag.build({"properties": "こわれている"}) == []
    assert ag.build({"properties": [None, "x"]}) == []
    assert ag.build(_inv([_p("1")]), "こわれている")[0]["gtm"]["n"] == 0


# ============================================================
#  get / overview
# ============================================================

def test_get_by_key():
    inv = _inv([_p("1", "A社", "10"), _p("2", "B社", "20")])
    assert ag.get(inv, None, "10")["name"] == "A社"
    assert ag.get(inv, None, "存在しない") is None


def test_overview():
    inv = _inv([_p("1", "A社", "10"), _p("2", "A社", "10"),
                _p("3", "B社", "20", grade="F")])
    ov = ag.overview(ag.build(inv))
    assert ov["n_groups"] == 2
    assert ov["n_properties"] == 3
    assert ov["n_bad"] == 1
    assert ov["n_single"] == 1   # B社は1件だけ


def test_overview_handles_empty():
    ov = ag.overview([])
    assert ov["n_groups"] == 0 and ov["n_bad"] == 0
