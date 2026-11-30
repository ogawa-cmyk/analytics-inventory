"""GA4アカウント単位の自動グループ。

クライアント機能（clients.py）は、プロパティを手で割り当てて初めて使える。
しかし実際には**GA4のアカウント名が既にクライアント名そのもの**であることが多く
（運用中の約470プロパティ・91アカウントでは、ほとんどが企業名そのものだった）、
手で作り直す労力に価値が見合わず、一度も使われていなかった。

そこで、収集済みのデータから**作業ゼロで**同じ見方を作る。
GTMコンテナとSearch Consoleサイトは crossref 経由で紐付ける
（GA4とGTMはアカウント体系が別で名前も一致しないため、名前では突き合わせない）。

手で作るクライアントは廃止しない。複数アカウントを1社として束ねたいとき
（例: 同じ会社のGA4アカウントが2つに分かれている場合）の
上位概念として残す。
"""
from __future__ import annotations

from typing import Any


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _stat(items: list[dict]) -> dict:
    """clients.summarize と同じ数え方（画面の見え方を揃えるため）。"""
    n = len(items)
    avg = round(sum((x.get("health_score") or 0) for x in items) / n, 1) if n else 0
    bad = sum(1 for x in items
              if not x.get("ann_excluded")
              and (x.get("health_grade") in ("D", "F") or x.get("has_error_alert")))
    return {"n": n, "avg": avg, "bad": bad}


def group_key(prop: dict) -> tuple[str, str]:
    """グループの単位。アカウントIDが正、表示名は見出し用。

    同名のアカウントが別IDで存在しうるのでIDで分ける。IDが無い古いデータは
    表示名だけで寄せる（空文字キーで全部ひとまとめにしない）。
    """
    aid = str(prop.get("account_id") or "").strip()
    name = str(prop.get("account_display_name") or "").strip() or "(アカウント名なし)"
    return (aid or name, name)


def build(inv: Any, cross: Any = None) -> list[dict]:
    """GA4アカウント単位のグループを、プロパティ数の多い順に返す。

    cross は crossref.build() の結果。渡すとGTMコンテナを紐付ける。
    渡さなければGA4プロパティだけのグループになる（それでも成立する）。
    """
    inv = inv if isinstance(inv, dict) else {}
    props = [p for p in _as_list(inv.get("properties")) if isinstance(p, dict)]
    cross = cross if isinstance(cross, dict) else {}
    prop_to_conts = cross.get("property_to_containers") or {}

    buckets: dict[str, dict] = {}
    for p in props:
        key, name = group_key(p)
        g = buckets.setdefault(key, {
            "key": key,
            "name": name,
            "account_id": str(p.get("account_id") or ""),
            "properties": [],
            "containers": [],
            "auth_emails": [],
            "_container_ids": set(),
        })
        g["properties"].append(p)
        email = str(p.get("auth_email") or "")
        if email and email not in g["auth_emails"]:
            g["auth_emails"].append(email)
        # 測定IDで紐づくGTMコンテナ。1コンテナが複数プロパティに紐づくので重複を除く
        for c in prop_to_conts.get(str(p.get("property_id")), []) or []:
            cid = str(c.get("container_id") or "")
            if cid and cid not in g["_container_ids"]:
                g["_container_ids"].add(cid)
                g["containers"].append(c)

    out = []
    for g in buckets.values():
        g.pop("_container_ids", None)
        ga4 = _stat(g["properties"])
        gtm = _stat(g["containers"])
        g["ga4"] = ga4
        g["gtm"] = gtm
        g["total_entities"] = ga4["n"] + gtm["n"]
        g["total_bad"] = ga4["bad"] + gtm["bad"]
        out.append(g)

    # 要対応が多い順 → 規模の大きい順。放っておけないものが上に来るように
    out.sort(key=lambda g: (-g["total_bad"], -g["ga4"]["n"], g["name"]))
    return out


def get(inv: Any, cross: Any, key: str) -> dict | None:
    """1グループだけ取り出す（詳細画面用）。"""
    for g in build(inv, cross):
        if g["key"] == str(key):
            return g
    return None


def overview(groups: list[dict]) -> dict:
    """一覧の上に出すKPI。"""
    groups = _as_list(groups)
    return {
        "n_groups": len(groups),
        "n_properties": sum(g["ga4"]["n"] for g in groups),
        "n_containers": sum(g["gtm"]["n"] for g in groups),
        "n_bad": sum(g["total_bad"] for g in groups),
        # 1プロパティだけのアカウントは畳んで出す（半数がこれに当たるため）
        "n_single": sum(1 for g in groups if g["ga4"]["n"] == 1),
    }
