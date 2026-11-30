"""Flask UI for the GA4/GTM inventory."""
import csv
import io
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, abort, jsonify, render_template, request, send_file

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def _safe_id(value: str) -> bool:
    """Reject path-traversal-prone identifiers before building a file path."""
    return bool(value) and bool(_SAFE_ID.match(value))

import ai_executor
import ai_prompts
import annotations as ann
import bulk_analyzer
import changes as changes_mod
import clients as clients_mod
import crossref
import diff as diff_mod
import external_events
import health
import integration
import notifications
import reliability
import thresholds
import update_check
from config import DEMO_MODE, DETAILS_DIR, GITHUB_REPO, GTM_DETAILS_DIR, SC_DETAILS_DIR, INVENTORY_PATH, SERVER_PORT, SITE_SCANS_DIR

app = Flask(__name__, template_folder="templates", static_folder="static")


_GTM_LIVE_CACHE: dict = {}


def _load_gtm_live(cid: str) -> dict | None:
    if cid in _GTM_LIVE_CACHE:
        return _GTM_LIVE_CACHE[cid]
    path = GTM_DETAILS_DIR / f"{cid}.json"
    if not path.exists():
        _GTM_LIVE_CACHE[cid] = None
        return None
    try:
        live = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        live = None
    _GTM_LIVE_CACHE[cid] = live
    return live


def _extract_domain(url: str | None) -> str:
    if not url:
        return ""
    s = url
    if s.startswith("https://"):
        s = s[8:]
    elif s.startswith("http://"):
        s = s[7:]
    s = s.split("/", 1)[0]
    if s.startswith("www."):
        s = s[4:]
    return s.lower()


def _load_inventory() -> dict:
    if not INVENTORY_PATH.exists():
        return {"generated_at": None, "properties": [], "gtm_containers": [], "sc_sites": [], "errors": []}
    inv = json.loads(INVENTORY_PATH.read_text(encoding="utf-8"))
    health.enrich_properties(inv.get("properties", []))
    ann.enrich_properties(inv.get("properties", []))
    ann.enrich_containers(inv.get("gtm_containers", []))
    ann.enrich_sc_sites(inv.get("sc_sites", []) or [])
    health.enrich_containers_with_score(inv.get("gtm_containers", []), _load_gtm_live)
    # SC enrichment uses GA4 domains for linkage detection.
    # Collect domains from each property's data stream URIs.
    ga4_domains: set = set()
    for p in inv.get("properties", []):
        pid = p.get("property_id")
        path = DETAILS_DIR / f"{pid}.json"
        if not path.exists():
            continue
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            for s in d.get("streams", []) or []:
                dom = _extract_domain(s.get("default_uri"))
                if dom:
                    ga4_domains.add(dom)
        except Exception:
            continue
    health.enrich_sc_sites(inv.get("sc_sites", []) or [], ga4_domains)
    return inv


@app.context_processor
def inject_globals():
    # cockpit_url は未設定が既定（連携なし）。取得に失敗しても画面は従来どおり描く。
    try:
        cockpit = integration.cockpit_url()
    except Exception:
        cockpit = None
    return {"all_tags": ann.all_tags(), "demo_mode": DEMO_MODE,
            "github_url": f"https://github.com/{GITHUB_REPO}",
            "cockpit_url": cockpit}


@app.route("/api/health")
def api_health():
    """姉妹ツール（UX-Testing-Tools 等）からの接続確認用。認証なし・読み取り専用の要約だけ返す。"""
    from config import VERSION
    inv = {}
    if INVENTORY_PATH.exists():
        try:
            inv = json.loads(INVENTORY_PATH.read_text(encoding="utf-8"))
        except Exception:
            inv = {}
    return jsonify({
        "status": "ok",
        "app": "analytics-inventory",
        "version": VERSION,
        "demo_mode": DEMO_MODE,
        "generated_at": inv.get("generated_at"),
        "property_count": inv.get("property_count", len(inv.get("properties") or [])),
        "gtm_container_count": inv.get("gtm_container_count", len(inv.get("gtm_containers") or [])),
        "sc_site_count": inv.get("sc_site_count", len(inv.get("sc_sites") or [])),
        # 相手側がバージョン文字列を解釈せずに出し分けられるようにする名札。
        # このキーが無い版（v1.4.2以前）は summary の追加フィールドを返さない。
        "api_features": integration.API_FEATURES,
    })


@app.route("/api/property/<pid>/summary")
def api_property_summary(pid: str):
    """姉妹ツール（UX-Testing-Tools 等）向け: 1プロパティの計測品質サマリー。認証なし・読み取り専用。

    UXTT側の Measure 節・診断詳細が、サイトに紐づくGA4プロパティの健全性をここから取り込む。
    """
    if not _safe_id(pid):
        return jsonify({"error": "invalid property id"}), 404
    path = DETAILS_DIR / f"{pid}.json"
    if not path.exists():
        return jsonify({"error": "property not found"}), 404
    try:
        detail = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return jsonify({"error": "failed to read property detail"}), 404
    summary = dict(detail.get("summary") or {})
    if not summary:
        return jsonify({"error": "property not found"}), 404
    # health_grade/health_score/alert_count は summary に保存されておらず、都度算出する
    # （property_detail のパターンと同じ: health.enrich_properties を1件に対して適用）。
    health.enrich_properties([summary])
    detail["summary"] = summary

    # 追加フィールド（monitoring/hostnames/key_events/recent_changes）は任意扱い。
    # 取得に失敗しても既存フィールドだけで応答を返す＝相手がどの版でも壊れない。
    ann_entry, change_events = None, None
    try:
        ann_entry = ann.get("properties", pid)
    except Exception:
        ann_entry = None
    try:
        change_events = changes_mod.filter_excluded(
            changes_mod.load_log(limit=changes_mod.MAX_LOG_ENTRIES))
    except Exception:
        change_events = None
    return jsonify(integration.property_payload(
        pid, detail, ann_entry=ann_entry, change_events=change_events))


@app.route("/")
def home():
    inv = _load_inventory()
    update_info = None
    if not DEMO_MODE:
        try:
            update_info = update_check.get_update_info()
        except Exception:
            update_info = None
    props = inv.get("properties", [])
    conts = inv.get("gtm_containers", [])
    alerts = health.alert_count_summary(props)
    gtm_alerts = health.container_alert_summary(conts)

    # === LAYER 1 — Top KPI ===
    grade_dist = Counter(p.get("health_grade") for p in props)
    gtm_grade_dist = Counter(c.get("health_grade") for c in conts)
    avg_score = round(sum((p.get("health_score") or 0) for p in props) / max(len(props), 1), 1)
    gtm_avg_score = round(sum((c.get("health_score") or 0) for c in conts) / max(len(conts), 1), 1)
    by_email = Counter(p.get("auth_email") for p in props)
    n_tracked = sum(1 for p in props if p.get("is_tracked"))
    n_ecom = sum(1 for p in props if p.get("is_ecommerce"))
    n_gtm_active = sum(1 for c in conts if (c.get("tag_count") or 0) > 0)
    n_gtm_ga4 = sum(1 for c in conts if c.get("ga4_measurement_ids"))
    n_gtm_ua = sum(1 for c in conts if c.get("_score_summary", {}).get("ua_count", 0) >= 1)
    snapshots_n = len(diff_mod.list_snapshots())

    # 収集そのものが健全だったか（認証切れ・件数の急減）。
    # 収集時に判定済みの結果を読むだけなので、画面表示は重くならない。
    try:
        import collection_health
        coll_health = collection_health.load()
    except Exception:
        coll_health = None

    # === LAYER 3 — AI panel ===
    import auto_diagnose
    auto_state = auto_diagnose.load_state()
    recent_jobs = bulk_analyzer.list_jobs(limit=5)
    ai_cov_prop = ai_executor.coverage_property()
    ai_cov_gtm = ai_executor.coverage_gtm()
    top_categories = ai_executor.top_issue_categories(top_n=5)

    # === LAYER 4 — Trends & highlights ===
    # 監視除外（ann_excluded）は要対応・変化・クロス参照の対象から外す
    mon_props = [p for p in props if not p.get("ann_excluded")]
    mon_conts = [c for c in conts if not c.get("ann_excluded")]
    # 直近7日の変化サマリー（詳細は /changes に集約）
    try:
        change_summary = changes_mod.summary_counts(changes_mod.recent_events(days=7, limit=500))
    except Exception:
        change_summary = {"critical": 0, "warn": 0, "info": 0, "total": 0}

    cross = crossref.build(mon_props, mon_conts)
    duplicate_mids = cross["duplicate_mids_in_containers"][:10]

    # Mismatch: GA4 properties whose MID is not received by any GTM container
    mismatch_props = []
    mid_to_cont = cross["mid_to_containers"]
    for p in mon_props:
        mids = p.get("measurement_ids") or []
        unrelated = [mid for mid in mids if mid and not mid_to_cont.get(mid)]
        if unrelated and p.get("is_tracked"):
            mismatch_props.append({"prop": p, "unmatched_mids": unrelated})
        if len(mismatch_props) >= 5:
            break

    # === SC stats ===
    sc_sites = inv.get("sc_sites") or []
    sc_grade_dist = Counter(s.get("health_grade") for s in sc_sites)
    sc_avg_score = round(sum((s.get("health_score") or 0) for s in sc_sites) / max(len(sc_sites), 1), 1) if sc_sites else 0
    sc_total_clicks = sum((s.get("clicks_28d") or 0) for s in sc_sites)
    sc_total_imps = sum((s.get("impressions_28d") or 0) for s in sc_sites)
    sc_alerts_summary = health.sc_alert_summary(sc_sites) if sc_sites else {"error_count": 0, "warn_count": 0, "issues": {"no_clicks": 0, "no_sitemap": 0, "low_ctr": 0, "no_ga4_link": 0}}

    # === LAYER 5 — Fixed assets ===
    fav_props = [p for p in props if p.get("ann_favorite")]
    fav_conts = [c for c in conts if c.get("ann_favorite")]
    tag_counter: Counter = Counter()
    for p in props:
        for t in (p.get("ann_tags") or []):
            tag_counter[t] += 1
    for c in conts:
        for t in (c.get("ann_tags") or []):
            tag_counter[t] += 1
    tag_dist = tag_counter.most_common(15)

    return render_template(
        "home.html",
        inv=inv,
        update_info=update_info,
        coll_health=coll_health,
        properties=props,
        containers=conts,
        # layer 1
        n_tracked=n_tracked, n_ecom=n_ecom,
        n_gtm_active=n_gtm_active, n_gtm_ga4=n_gtm_ga4, n_gtm_ua=n_gtm_ua,
        avg_score=avg_score, gtm_avg_score=gtm_avg_score,
        grade_dist=grade_dist, gtm_grade_dist=gtm_grade_dist,
        by_email=by_email, snapshot_count=snapshots_n,
        sc_sites=sc_sites, sc_grade_dist=sc_grade_dist, sc_avg_score=sc_avg_score,
        sc_total_clicks=sc_total_clicks, sc_total_imps=sc_total_imps,
        sc_alerts_summary=sc_alerts_summary,
        # layer 2
        alerts=alerts, gtm_alerts=gtm_alerts,
        duplicate_mids=duplicate_mids,
        # layer 3
        auto_state=auto_state, recent_jobs=recent_jobs,
        ai_cov_prop=ai_cov_prop, ai_cov_gtm=ai_cov_gtm,
        top_categories=top_categories,
        # layer 4
        change_summary=change_summary,
        mismatch_props=mismatch_props,
        # layer 5
        fav_props=fav_props, fav_conts=fav_conts,
        tag_dist=tag_dist,
    )


@app.route("/properties")
def properties_view():
    inv = _load_inventory()
    return render_template("index.html", inv=inv, properties=inv.get("properties", []))


@app.route("/gtm")
def gtm_view():
    inv = _load_inventory()
    cross = crossref.build(inv.get("properties", []), inv.get("gtm_containers", []))
    cont_to_props = cross["container_to_properties"]
    names_by_cid: dict[str, dict] = {}
    has_detail: dict[str, bool] = {}
    for c in inv.get("gtm_containers", []):
        cid = c.get("container_id")
        if not cid:
            continue
        path = GTM_DETAILS_DIR / f"{cid}.json"
        has_detail[cid] = path.exists()
        if not path.exists():
            names_by_cid[cid] = {"tags": [], "triggers": [], "variables": []}
            continue
        try:
            live = json.loads(path.read_text(encoding="utf-8"))
            names_by_cid[cid] = {
                "tags": [t.get("name", "") for t in (live.get("tag") or [])],
                "triggers": [t.get("name", "") for t in (live.get("trigger") or [])],
                "variables": [v.get("name", "") for v in (live.get("variable") or [])],
            }
        except Exception:
            names_by_cid[cid] = {"tags": [], "triggers": [], "variables": []}
    return render_template("gtm.html", inv=inv, containers=inv.get("gtm_containers", []),
                           names_by_cid=names_by_cid, has_detail=has_detail,
                           cont_to_props=cont_to_props)


@app.route("/property/<pid>")
def property_detail(pid: str):
    if not _safe_id(pid):
        abort(404)
    path = DETAILS_DIR / f"{pid}.json"
    if not path.exists():
        abort(404)
    detail = json.loads(path.read_text(encoding="utf-8"))
    inv = _load_inventory()
    summary = detail.get("summary") or {}
    # Re-enrich the summary for the detail page
    health.enrich_properties([summary])
    ann.enrich_properties([summary])
    detail["summary"] = summary
    detail["score"] = health.score_property(summary)
    detail["alerts"] = health.detect_alerts(summary)
    prev = diff_mod.previous_snapshot_for(pid)
    detail["diff"] = diff_mod.diff_property(summary, prev)
    detail["annotation"] = ann.get("properties", str(pid))
    cross = crossref.build(inv.get("properties", []), inv.get("gtm_containers", []))
    detail["linked_containers"] = cross["property_to_containers"].get(pid, [])
    detail["ai_templates"] = ai_prompts.list_for_property(detail)
    detail["latest_ai_run"] = ai_executor.latest_run(pid)
    detail["ai_runs"] = ai_executor.list_runs(pid)
    import manual_checks
    import quality as quality_mod
    # 公開実装スキャンを実行済みか。未実行なら説明ごと畳んで表示する。
    has_scan = (SITE_SCANS_DIR / f"{pid}.json").exists()
    return render_template("property.html", d=detail, pid=pid, inv=inv,
                           has_scan=has_scan,
                           ai_services=ai_prompts.AI_SERVICES,
                           manual_checks=manual_checks.PROPERTY_MANUAL_CHECKS,
                           judgement_labels=quality_mod.JUDGEMENT_LABELS)


@app.route("/api/property/<pid>/ai_analyze", methods=["POST"])
def api_property_ai_analyze(pid: str):
    path = DETAILS_DIR / f"{pid}.json"
    if not path.exists():
        abort(404)
    detail = json.loads(path.read_text(encoding="utf-8"))
    body = request.get_json(force=True, silent=True) or {}
    model = body.get("model") or ai_executor.DEFAULT_MODEL
    extra = body.get("extra", "")
    inv = _load_inventory()
    cross = crossref.build(inv.get("properties", []), inv.get("gtm_containers", []))
    linked = cross["property_to_containers"].get(pid, [])
    result = ai_executor.analyze_property(detail, linked, model=model, extra_instructions=extra)
    return jsonify(result)


@app.route("/api/property/<pid>/site_scan", methods=["POST", "GET"])
def api_site_scan(pid: str):
    """公開実装スキャン。POSTで実行（対象サイトへHTTPアクセスが発生）、GETで保存済み結果を返す。

    スキャン先はプロパティのWebストリームに登録された default_uri のみ
    （任意URLを受け付けない — 保存済みの自分の管理対象だけを見る）。
    """
    if not _safe_id(pid):
        abort(404)
    scan_path = SITE_SCANS_DIR / f"{pid}.json"
    if request.method == "GET":
        if not scan_path.exists():
            return jsonify({"exists": False})
        return jsonify({"exists": True, **json.loads(scan_path.read_text(encoding="utf-8"))})

    if DEMO_MODE:
        return jsonify({"error": "デモモードでは外部サイトへのアクセスを行いません"}), 403
    detail_path = DETAILS_DIR / f"{pid}.json"
    if not detail_path.exists():
        abort(404)
    detail = json.loads(detail_path.read_text(encoding="utf-8"))
    url = next((s.get("default_uri") for s in detail.get("streams") or []
                if s.get("default_uri")), None)
    if not url:
        return jsonify({"error": "WebストリームにサイトURL（default_uri）が登録されていません"}), 400

    from collectors import site_scan as site_scan_mod
    inv = _load_inventory()
    known_gtm = [c.get("public_id") for c in inv.get("gtm_containers", []) if c.get("public_id")]
    known_mids = (detail.get("summary") or {}).get("measurement_ids") or []
    try:
        scan = site_scan_mod.scan_site(url)
    except Exception as e:
        return jsonify({"error": f"サイトの取得に失敗しました: {type(e).__name__}: {str(e)[:120]}"}), 502
    result = {
        "scanned_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "scan": scan,
        "analysis": site_scan_mod.analyze(scan, known_mids, known_gtm),
    }
    scan_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return jsonify({"exists": True, **result})


@app.route("/api/property/<pid>/ai_run/<stamp>")
def api_property_ai_run(pid: str, stamp: str):
    if not (_safe_id(pid) and _safe_id(stamp)):
        abort(404)
    run = ai_executor.load_run(pid, stamp)
    if not run:
        abort(404)
    return jsonify(run)


@app.route("/api/bulk/estimate")
def api_bulk_estimate():
    n = int(request.args.get("n") or 0)
    model = request.args.get("model") or ai_executor.DEFAULT_MODEL
    return jsonify(bulk_analyzer.estimate_cost(model, n))


@app.route("/api/bulk/select_alerted")
def api_bulk_select_alerted():
    inv = _load_inventory()
    max_n = int(request.args.get("max") or bulk_analyzer.DEFAULT_MAX_BATCH)
    ids = bulk_analyzer.select_properties_alerted(inv, max_n=max_n)
    return jsonify({"property_ids": ids, "n": len(ids)})


@app.route("/api/alerts/<kind>")
def api_alerts(kind: str):
    inv = _load_inventory()
    # 監視除外はドリルダウンにも出さない
    props = [p for p in (inv.get("properties", []) or []) if not p.get("ann_excluded")]
    conts = [c for c in (inv.get("gtm_containers", []) or []) if not c.get("ann_excluded")]
    inv["sc_sites"] = [s for s in (inv.get("sc_sites") or []) if not s.get("ann_excluded")]
    items: list = []

    if kind == "untracked":
        for p in props:
            if p.get("is_tracked") is False:
                items.append({
                    "kind": "property", "id": p.get("property_id"),
                    "name": p.get("display_name"), "subtitle": p.get("auth_email"),
                    "grade": p.get("health_grade"),
                    "link": f"/property/{p.get('property_id')}",
                    "extra": f"sessions7d={(p.get('sessions_7d') or 0):,}",
                })
    elif kind == "no_ke":
        for p in props:
            if (p.get("key_event_count") or 0) == 0:
                items.append({
                    "kind": "property", "id": p.get("property_id"),
                    "name": p.get("display_name"), "subtitle": p.get("auth_email"),
                    "grade": p.get("health_grade"),
                    "link": f"/property/{p.get('property_id')}",
                    "extra": f"events7d={(p.get('events_7d') or 0):,}",
                })
    elif kind == "no_streams":
        for p in props:
            if (p.get("stream_count") or 0) == 0:
                items.append({
                    "kind": "property", "id": p.get("property_id"),
                    "name": p.get("display_name"), "subtitle": p.get("auth_email"),
                    "grade": p.get("health_grade"),
                    "link": f"/property/{p.get('property_id')}",
                })
    elif kind == "api_err":
        for p in props:
            if p.get("data_api_ok") is False:
                items.append({
                    "kind": "property", "id": p.get("property_id"),
                    "name": p.get("display_name"), "subtitle": p.get("auth_email"),
                    "grade": p.get("health_grade"),
                    "link": f"/property/{p.get('property_id')}",
                    "extra": (p.get("data_api_error") or "")[:80],
                })
    elif kind == "cd_overflow":
        for p in props:
            if (p.get("custom_dimension_count") or 0) > thresholds.get()["cd_warn"]:
                items.append({
                    "kind": "property", "id": p.get("property_id"),
                    "name": p.get("display_name"), "subtitle": p.get("auth_email"),
                    "grade": p.get("health_grade"),
                    "link": f"/property/{p.get('property_id')}",
                    "extra": f"CD {p.get('custom_dimension_count')}件",
                })
    elif kind == "ua_left":
        for c in conts:
            if (c.get("_score_summary") or {}).get("ua_count", 0) >= thresholds.get()["ua_warn"]:
                items.append({
                    "kind": "container", "id": c.get("container_id"),
                    "name": c.get("name"), "subtitle": f"{c.get('account_name')} / {c.get('auth_email')}",
                    "grade": c.get("health_grade"),
                    "link": f"/gtm/{c.get('container_id')}/tag",
                    "extra": f"UA系{c['_score_summary']['ua_count']}件 / 全{c.get('tag_count', 0)}タグ",
                })
    elif kind == "no_ga4":
        for c in conts:
            if not (c.get("ga4_measurement_ids") or []):
                items.append({
                    "kind": "container", "id": c.get("container_id"),
                    "name": c.get("name"), "subtitle": f"{c.get('account_name')} / {c.get('auth_email')}",
                    "grade": c.get("health_grade"),
                    "link": f"/gtm/{c.get('container_id')}/tag",
                    "extra": f"タグ{c.get('tag_count', 0)}件",
                })
    elif kind == "no_tags":
        for c in conts:
            if (c.get("tag_count") or 0) == 0:
                items.append({
                    "kind": "container", "id": c.get("container_id"),
                    "name": c.get("name"), "subtitle": f"{c.get('account_name')} / {c.get('auth_email')}",
                    "grade": c.get("health_grade"),
                    "link": f"/gtm/{c.get('container_id')}/tag",
                })
    elif kind == "duplicate_mids":
        cross = crossref.build(props, conts)
        for d in cross["duplicate_mids_in_containers"]:
            items.append({
                "kind": "duplicate_mid",
                "name": d.get("mid"),
                "subtitle": f"{len(d.get('containers') or [])} コンテナで使用",
                "containers": d.get("containers"),
            })
    elif kind == "sc_no_clicks":
        for s in (inv.get("sc_sites") or []):
            if (s.get("clicks_28d") or 0) == 0:
                items.append({
                    "kind": "sc_site", "id": s.get("site_hash"),
                    "name": s.get("site_url"), "subtitle": s.get("auth_email"),
                    "grade": s.get("health_grade"),
                    "link": f"/sc/{s.get('site_hash')}",
                    "extra": f"imp={s.get('impressions_28d') or 0}",
                })
    elif kind == "sc_no_sitemap":
        for s in (inv.get("sc_sites") or []):
            if (s.get("sitemap_count") or 0) == 0:
                items.append({
                    "kind": "sc_site", "id": s.get("site_hash"),
                    "name": s.get("site_url"), "subtitle": s.get("auth_email"),
                    "grade": s.get("health_grade"),
                    "link": f"/sc/{s.get('site_hash')}",
                })
    elif kind == "sc_sitemap_errors":
        for s in (inv.get("sc_sites") or []):
            if (s.get("sitemap_errors") or 0) > 0:
                items.append({
                    "kind": "sc_site", "id": s.get("site_hash"),
                    "name": s.get("site_url"), "subtitle": s.get("auth_email"),
                    "grade": s.get("health_grade"),
                    "link": f"/sc/{s.get('site_hash')}",
                    "extra": f"errors={s.get('sitemap_errors')}",
                })
    elif kind == "sc_low_ctr":
        for s in (inv.get("sc_sites") or []):
            ctr = s.get("ctr_28d") or 0
            if 0 < ctr < 0.005 and (s.get("impressions_28d") or 0) > 1000:
                items.append({
                    "kind": "sc_site", "id": s.get("site_hash"),
                    "name": s.get("site_url"), "subtitle": s.get("auth_email"),
                    "grade": s.get("health_grade"),
                    "link": f"/sc/{s.get('site_hash')}",
                    "extra": f"CTR={ctr*100:.2f}% / imp={s.get('impressions_28d') or 0:,}",
                })
    elif kind == "sc_no_ga4":
        for s in (inv.get("sc_sites") or []):
            if not s.get("has_ga4_link"):
                items.append({
                    "kind": "sc_site", "id": s.get("site_hash"),
                    "name": s.get("site_url"), "subtitle": s.get("auth_email"),
                    "grade": s.get("health_grade"),
                    "link": f"/sc/{s.get('site_hash')}",
                })
    elif kind == "mismatch":
        cross = crossref.build(props, conts)
        mid_to_cont = cross["mid_to_containers"]
        for p in props:
            if not p.get("is_tracked"):
                continue
            mids = p.get("measurement_ids") or []
            unrelated = [mid for mid in mids if mid and not mid_to_cont.get(mid)]
            if unrelated:
                items.append({
                    "kind": "mismatch",
                    "id": p.get("property_id"),
                    "name": p.get("display_name"),
                    "subtitle": p.get("auth_email"),
                    "grade": p.get("health_grade"),
                    "link": f"/property/{p.get('property_id')}",
                    "unmatched_mids": unrelated,
                })
    elif kind == "quality":
        for p in props:
            q = p.get("quality") or {}
            n_err = q.get("error") or 0
            n_warn = q.get("warn") or 0
            if n_err + n_warn == 0:
                continue
            items.append({
                "kind": "property", "id": p.get("property_id"),
                "name": p.get("display_name"), "subtitle": p.get("auth_email"),
                "grade": p.get("health_grade"),
                "link": f"/property/{p.get('property_id')}#sec-quality",
                "extra": f"重大{n_err}件 / 要確認{n_warn}件",
            })
        items.sort(key=lambda i: i.get("extra", ""), reverse=True)
    elif kind == "dup_ad_labels":
        for c in conts:
            groups = (c.get("_score_summary") or {}).get("awct_dup_groups") or []
            if not groups:
                continue
            names = "、".join(groups[0].get("tags", [])[:3])
            items.append({
                "kind": "container", "id": c.get("container_id"),
                "name": c.get("name"), "subtitle": f"{c.get('account_name')} / {c.get('auth_email')}",
                "grade": c.get("health_grade"),
                "link": f"/gtm/{c.get('container_id')}/tag",
                "extra": f"{len(groups)}組重複（{names}）",
            })
    elif kind == "ua_in_html":
        for c in conts:
            tags = (c.get("_score_summary") or {}).get("html_ua_tags") or []
            if not tags:
                continue
            items.append({
                "kind": "container", "id": c.get("container_id"),
                "name": c.get("name"), "subtitle": f"{c.get('account_name')} / {c.get('auth_email')}",
                "grade": c.get("health_grade"),
                "link": f"/gtm/{c.get('container_id')}/tag",
                "extra": f"{len(tags)}本（{'、'.join(tags[:3])}）",
            })

    return jsonify({"kind": kind, "count": len(items), "items": items})


@app.route("/api/auto_diagnose/run", methods=["POST"])
def api_auto_diagnose_run():
    import auto_diagnose
    state = auto_diagnose.run()
    return jsonify(state)


@app.route("/api/bulk/start", methods=["POST"])
def api_bulk_start():
    body = request.get_json(force=True, silent=True) or {}
    ids = body.get("property_ids") or []
    model = body.get("model") or ai_executor.DEFAULT_MODEL
    extra = body.get("extra", "")
    label = body.get("label", "")
    if not ids:
        return jsonify({"error": "property_ids が空です"}), 400
    job = bulk_analyzer.create_job(ids, model=model, extra=extra, label=label)
    bulk_analyzer.start_job(job["job_id"])
    return jsonify({"job_id": job["job_id"], "status": job["status"], "estimate": job["estimate"]})


@app.route("/api/bulk/<job_id>/status")
def api_bulk_status(job_id: str):
    job = bulk_analyzer.get_job(job_id)
    if not job:
        abort(404)
    return jsonify({
        "job_id": job_id,
        "status": job["status"],
        "n_total": len(job["property_ids"]),
        "n_done": len(job["results"]),
        "n_error": sum(1 for r in job["results"] if r.get("error")),
        "current_property": job["property_ids"][len(job["results"])] if job["status"] == "running" and len(job["results"]) < len(job["property_ids"]) else None,
        "estimate": job["estimate"],
        "actual_tokens": job.get("actual_tokens"),
        "actual_usd": job.get("actual_usd"),
        "finished_at": job.get("finished_at"),
    })


@app.route("/bulk")
def bulk_list():
    jobs = bulk_analyzer.list_jobs()
    inv = _load_inventory()
    import auto_diagnose
    auto_state = auto_diagnose.load_state()
    # 最後まで走らなかったジョブ（サーバー再起動やバッチ終了で中断したもの）。
    # 放っておくと溜まり続けるので、画面から掃除できるようにする。
    try:
        stale = bulk_analyzer.stale_jobs()
    except Exception:
        stale = []
    return render_template("bulk_list.html", inv=inv, jobs=jobs,
                           auto_state=auto_state, stale=stale)


@app.route("/api/bulk/discard_stale", methods=["POST"])
def api_bulk_discard_stale():
    """中断したまま残っているジョブの記録をまとめて削除する。

    記録を消すだけで、AIの再実行はしない（勝手に課金を発生させない）。
    """
    if DEMO_MODE:
        return jsonify({"ok": False, "error": "デモ環境では無効です"}), 403
    n = 0
    for job in bulk_analyzer.stale_jobs():
        if bulk_analyzer.discard_job(job["job_id"]):
            n += 1
    return jsonify({"ok": True, "deleted": n})


@app.route("/bulk/<job_id>")
def bulk_view(job_id: str):
    job = bulk_analyzer.get_job(job_id)
    if not job:
        abort(404)
    inv = _load_inventory()
    top_issues = bulk_analyzer.aggregate_top_issues(job, top_n=20)
    return render_template("bulk_view.html", inv=inv, job=job, top_issues=top_issues)


@app.route("/api/property/<pid>/ai_prompt")
def api_property_ai_prompt(pid: str):
    tpl = request.args.get("template")
    if not tpl:
        abort(400)
    path = DETAILS_DIR / f"{pid}.json"
    if not path.exists():
        abort(404)
    detail = json.loads(path.read_text(encoding="utf-8"))
    inv = _load_inventory()
    cross = crossref.build(inv.get("properties", []), inv.get("gtm_containers", []))
    linked = cross["property_to_containers"].get(pid, [])
    prompt = ai_prompts.render(tpl, detail, linked_containers=linked)
    return jsonify({"prompt": prompt})


@app.route("/gtm/<cid>/download")
def gtm_download(cid: str):
    if not _safe_id(cid):
        abort(404)
    path = GTM_DETAILS_DIR / f"{cid}.json"
    if not path.exists():
        abort(404)
    inv = _load_inventory()
    container = next((c for c in inv.get("gtm_containers", []) if c.get("container_id") == cid), {})
    safe_name = (container.get("name") or cid).replace("/", "_").replace("\\", "_").replace(" ", "_")
    return send_file(
        path,
        as_attachment=True,
        download_name=f"gtm_{safe_name}_{cid}.json",
        mimetype="application/json",
    )


@app.route("/gtm/<cid>/<kind>")
def gtm_detail(cid: str, kind: str):
    if kind not in ("tag", "trigger", "variable") or not _safe_id(cid):
        abort(404)
    path = GTM_DETAILS_DIR / f"{cid}.json"
    if not path.exists():
        abort(404)
    live = json.loads(path.read_text(encoding="utf-8"))
    inv = _load_inventory()
    container = next((c for c in inv.get("gtm_containers", []) if c.get("container_id") == cid), {})
    triggers_by_id = {t.get("triggerId"): t for t in (live.get("trigger") or [])}
    variables_by_name = {v.get("name"): v for v in (live.get("variable") or [])}
    cross = crossref.build(inv.get("properties", []), inv.get("gtm_containers", []))
    linked_props = cross["container_to_properties"].get(cid, [])
    return render_template(
        "gtm_detail.html",
        cid=cid,
        kind=kind,
        live=live,
        container=container,
        items=live.get(kind, []) or [],
        triggers_by_id=triggers_by_id,
        variables_by_name=variables_by_name,
        inv=inv,
        linked_props=linked_props,
        latest_ai_run=ai_executor.latest_gtm_run(cid),
        ai_runs=ai_executor.list_gtm_runs(cid),
        ai_services=ai_prompts.AI_SERVICES,
    )


@app.route("/api/gtm/<cid>/ai_analyze", methods=["POST"])
def api_gtm_ai_analyze(cid: str):
    path = GTM_DETAILS_DIR / f"{cid}.json"
    if not path.exists():
        abort(404)
    live = json.loads(path.read_text(encoding="utf-8"))
    inv = _load_inventory()
    container = next((c for c in inv.get("gtm_containers", []) if c.get("container_id") == cid), {})
    body = request.get_json(force=True, silent=True) or {}
    model = body.get("model") or ai_executor.DEFAULT_MODEL
    extra = body.get("extra", "")
    cross = crossref.build(inv.get("properties", []), inv.get("gtm_containers", []))
    linked_props = cross["container_to_properties"].get(cid, [])
    result = ai_executor.analyze_container(container, live, linked_props, model=model, extra_instructions=extra)
    return jsonify(result)


@app.route("/api/gtm/<cid>/ai_run/<stamp>")
def api_gtm_ai_run(cid: str, stamp: str):
    if not (_safe_id(cid) and _safe_id(stamp)):
        abort(404)
    run = ai_executor.load_gtm_run(cid, stamp)
    if not run:
        abort(404)
    return jsonify(run)


@app.route("/api/annotate", methods=["POST"])
def api_annotate():
    data = request.get_json(force=True, silent=True) or request.form
    kind = data.get("kind")
    key = str(data.get("key") or "")
    if kind not in ("properties", "containers", "sc_sites") or not key:
        return jsonify({"ok": False, "error": "kind/key invalid"}), 400
    payload = {}
    if "tags" in data:
        payload["tags"] = data["tags"]
    if "note" in data:
        payload["note"] = data["note"]
    for bkey in ("favorite", "excluded"):
        if bkey in data:
            v = data[bkey]
            if isinstance(v, str):
                v = v.lower() in ("1", "true", "yes", "on")
            payload[bkey] = v
    if "snooze_days" in data:
        try:
            days = int(data["snooze_days"])
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "snooze_daysは数値で指定してください"}), 400
        if days > 0:
            from datetime import date as _date, timedelta as _td
            payload["snooze_until"] = (_date.today() + _td(days=days)).isoformat()
            payload.setdefault("excluded", False)
        else:
            payload["snooze_until"] = None
    elif payload.get("excluded") is True:
        payload["snooze_until"] = None  # 恒久除外にしたらスヌーズは解除
    cur = ann.set_annotation(kind, key, **payload)
    return jsonify({"ok": True, "current": cur, "all_tags": ann.all_tags()})


def _csv_response(rows: list[list], filename: str) -> Response:
    buf = io.StringIO()
    buf.write("﻿")
    w = csv.writer(buf)
    for r in rows:
        w.writerow(r)
    return Response(buf.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.route("/export/properties.csv")
def export_properties_csv():
    inv = _load_inventory()
    rows = [["auth_email", "account_id", "account_name", "property_id", "display_name",
             "is_tracked", "sessions_7d", "events_7d", "key_event_count", "key_events",
             "is_ecommerce", "custom_dimension_count", "custom_metric_count", "stream_count",
             "measurement_ids", "my_roles", "health_score", "health_grade", "alerts",
             "ann_favorite", "ann_tags", "ann_note"]]
    for p in inv.get("properties", []):
        alerts = health.detect_alerts(p)
        rows.append([
            p.get("auth_email"), p.get("account_id"), p.get("account_display_name"),
            p.get("property_id"), p.get("display_name"),
            p.get("is_tracked"), p.get("sessions_7d"), p.get("events_7d"),
            p.get("key_event_count"), ", ".join(p.get("key_event_names") or []),
            p.get("is_ecommerce"), p.get("custom_dimension_count"), p.get("custom_metric_count"),
            p.get("stream_count"), ", ".join(p.get("measurement_ids") or []),
            ", ".join(p.get("my_roles") or []),
            p.get("health_score"), p.get("health_grade"),
            " | ".join(f"[{a['level']}] {a['message']}" for a in alerts),
            p.get("ann_favorite"), ", ".join(p.get("ann_tags") or []), p.get("ann_note"),
        ])
    return _csv_response(rows, f"ga4_properties_{datetime.now().strftime('%Y%m%d')}.csv")


@app.route("/export/gtm.csv")
def export_gtm_csv():
    inv = _load_inventory()
    rows = [["auth_email", "account_name", "container_id", "container_name", "public_id",
             "usage_context", "domain_name", "tag_count", "trigger_count", "variable_count",
             "ga4_measurement_ids", "version_name", "ann_favorite", "ann_tags", "ann_note"]]
    for c in inv.get("gtm_containers", []):
        rows.append([
            c.get("auth_email"), c.get("account_name"), c.get("container_id"), c.get("name"),
            c.get("public_id"),
            ", ".join(c.get("usage_context") or []),
            ", ".join(c.get("domain_name") or []),
            c.get("tag_count"), c.get("trigger_count"), c.get("variable_count"),
            ", ".join(c.get("ga4_measurement_ids") or []),
            c.get("version_name"),
            c.get("ann_favorite"), ", ".join(c.get("ann_tags") or []), c.get("ann_note"),
        ])
    return _csv_response(rows, f"gtm_containers_{datetime.now().strftime('%Y%m%d')}.csv")


@app.route("/api/inventory")
def api_inventory():
    return jsonify(_load_inventory())


@app.route("/api/property/<pid>")
def api_property(pid: str):
    if not _safe_id(pid):
        abort(404)
    path = DETAILS_DIR / f"{pid}.json"
    if not path.exists():
        abort(404)
    return jsonify(json.loads(path.read_text(encoding="utf-8")))


_INDEXER_LOG = Path(__file__).parent / "indexer.log"


@app.route("/search-console")
def sc_list():
    inv = _load_inventory()
    sites = inv.get("sc_sites") or []
    # Build GA4 lookup for linked properties
    ga4_props_by_domain: dict = {}
    for p in inv.get("properties", []):
        pid = p.get("property_id")
        path = DETAILS_DIR / f"{pid}.json"
        if not path.exists():
            continue
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            for stream in d.get("streams", []) or []:
                dom = _extract_domain(stream.get("default_uri"))
                if dom:
                    ga4_props_by_domain.setdefault(dom, []).append(p)
        except Exception:
            continue
    site_to_ga4: dict = {}
    for s in sites:
        dom = (s.get("domain") or "").lower()
        if dom.startswith("www."):
            dom = dom[4:]
        site_to_ga4[s.get("site_hash")] = ga4_props_by_domain.get(dom, [])
    return render_template("sc.html", inv=inv, sites=sites, site_to_ga4=site_to_ga4)


@app.route("/sc/<site_hash>")
def sc_detail(site_hash: str):
    if not _safe_id(site_hash):
        abort(404)
    path = SC_DETAILS_DIR / f"{site_hash}.json"
    if not path.exists():
        abort(404)
    detail = json.loads(path.read_text(encoding="utf-8"))
    inv = _load_inventory()
    # Enrich summary inline
    summary = detail.get("summary") or {}
    ga4_domains: set = set()
    for p in inv.get("properties", []):
        pid = p.get("property_id")
        dpath = DETAILS_DIR / f"{pid}.json"
        if not dpath.exists():
            continue
        try:
            d = json.loads(dpath.read_text(encoding="utf-8"))
            for stream in d.get("streams", []) or []:
                dom = _extract_domain(stream.get("default_uri"))
                if dom:
                    ga4_domains.add(dom)
        except Exception:
            continue
    health.enrich_sc_sites([summary], ga4_domains)
    detail["summary"] = summary

    # Linked GA4 properties
    sdom = (summary.get("domain") or "").lower()
    if sdom.startswith("www."):
        sdom = sdom[4:]
    linked_ga4 = []
    for p in inv.get("properties", []):
        pid = p.get("property_id")
        dpath = DETAILS_DIR / f"{pid}.json"
        if not dpath.exists():
            continue
        try:
            d = json.loads(dpath.read_text(encoding="utf-8"))
            for stream in d.get("streams", []) or []:
                dom = _extract_domain(stream.get("default_uri"))
                if dom == sdom or (dom and (dom.endswith("." + sdom) or sdom.endswith("." + dom))):
                    linked_ga4.append(p)
                    break
        except Exception:
            continue

    return render_template("sc_detail.html", inv=inv, d=detail, summary=summary, linked_ga4=linked_ga4)


@app.route("/errors")
def errors_page():
    inv = _load_inventory()
    errors = inv.get("errors", []) or []
    from collections import Counter as _C
    by_stage = _C(e.get("stage") for e in errors)
    by_email = _C(e.get("email") for e in errors)
    return render_template("errors.html", inv=inv, errors=errors, by_stage=by_stage, by_email=by_email)


@app.route("/help")
def help_page():
    inv = _load_inventory()
    return render_template("help.html", inv=inv)


@app.route("/usage")
def usage_page():
    inv = _load_inventory()
    return render_template("usage.html", inv=inv)


# ============================================================
#  変化ログ（変化点検知）
# ============================================================

@app.route("/changes")
def changes_page():
    inv = _load_inventory()
    events = changes_mod.filter_excluded(changes_mod.load_log(limit=500))
    # ログが空でもスナップショットが2件以上あればオンザフライで計算して表示
    computed_live = False
    if not events:
        snaps = diff_mod.list_snapshots()
        if len(snaps) >= 2:
            cur = diff_mod.load_snapshot(snaps[0]["file"]) or {}
            prev = diff_mod.load_snapshot(snaps[1]["file"]) or {}
            events = changes_mod.detect_changes(cur, prev, exclude=changes_mod.monitoring_exclusions())
            for e in events:
                e["snapshot"] = snaps[0]["stamp"]
                e["prev_snapshot"] = snaps[1]["stamp"]
            computed_live = True
    counts = changes_mod.summary_counts(events)
    # 改善コックピットから受け取った施策があれば同じ時間軸に重ねる。
    # 受け取っていなければ空＝従来どおりの表示になる。
    try:
        ext = external_events.load()
    except Exception:
        ext = []
    rows = external_events.timeline(events, ext)
    return render_template("changes.html", inv=inv, events=events, rows=rows,
                           ext_count=len(ext), counts=counts, computed_live=computed_live,
                           snapshot_count=len(diff_mod.list_snapshots()))


@app.route("/api/changes")
def api_changes():
    limit = min(int(request.args.get("limit", 100)), 1000)
    return jsonify({"events": changes_mod.filter_excluded(changes_mod.load_log(limit=limit))})


# ============================================================
#  クライアント別グループ
# ============================================================

_CLIENT_ID_RE = re.compile(r"^cl_[0-9a-f]{8}$")


@app.route("/clients")
def clients_page():
    inv = _load_inventory()
    cs = clients_mod.list_clients()
    cards = []
    for cid, c in cs.items():
        cards.append({"client_id": cid, **c, "summary": clients_mod.summarize(c, inv)})

    # GA4アカウント単位の自動グループ。手で割り当てなくても同じ見方ができる。
    # （アカウント名が実質クライアント名になっているため）
    try:
        import account_groups
        cross = crossref.build(inv.get("properties") or [], inv.get("gtm_containers") or [])
        groups = account_groups.build(inv, cross)
        groups_overview = account_groups.overview(groups)
    except Exception:
        groups, groups_overview = [], {}
    return render_template("clients.html", inv=inv, clients=cards,
                           groups=groups, groups_overview=groups_overview)


@app.route("/accounts/<path:key>")
def account_group_detail(key: str):
    """GA4アカウント単位の詳細。クライアント詳細と同じ見方を、割り当てなしで出す。"""
    import account_groups
    inv = _load_inventory()
    cross = crossref.build(inv.get("properties") or [], inv.get("gtm_containers") or [])
    g = account_groups.get(inv, cross, key)
    if not g:
        abort(404)
    return render_template("account_detail.html", inv=inv, g=g)


@app.route("/clients/<cid>")
def client_detail_page(cid: str):
    if not _CLIENT_ID_RE.match(cid):
        abort(404)
    c = clients_mod.get(cid)
    if c is None:
        abort(404)
    inv = _load_inventory()
    ent = clients_mod.resolve_entities(c, inv)
    summary = clients_mod.summarize(c, inv)
    events = clients_mod.client_change_events(c, days=30, limit=30)
    return render_template("client_detail.html", inv=inv, cid=cid, client=c,
                           ent=ent, summary=summary, events=events,
                           all_props=inv.get("properties", []),
                           all_conts=inv.get("gtm_containers", []),
                           all_sites=inv.get("sc_sites", []) or [])


@app.route("/clients/<cid>/report.pdf")
def client_report_pdf(cid: str):
    if not _CLIENT_ID_RE.match(cid):
        abort(404)
    c = clients_mod.get(cid)
    if c is None:
        abort(404)
    import client_report
    inv = _load_inventory()
    pdf_bytes = client_report.build_pdf(c, inv)
    fname = f"health-report-{cid}-{datetime.now().strftime('%Y%m%d')}.pdf"
    return Response(pdf_bytes, mimetype="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@app.route("/api/clients", methods=["POST"])
def api_clients_create():
    data = request.get_json(silent=True) or {}
    c = clients_mod.create(data.get("name") or "", data.get("note") or "")
    return jsonify({"ok": True, "client": c})


@app.route("/api/clients/<cid>", methods=["POST"])
def api_clients_update(cid: str):
    if not _CLIENT_ID_RE.match(cid):
        return jsonify({"ok": False, "error": "invalid id"}), 400
    data = request.get_json(silent=True) or {}
    if data.get("_delete"):
        ok = clients_mod.delete(cid)
        return jsonify({"ok": ok})
    allowed = {k: v for k, v in data.items()
               if k in ("name", "note", "property_ids", "container_ids", "site_hashes")}
    c = clients_mod.update(cid, **allowed)
    if c is None:
        return jsonify({"ok": False, "error": "not found"}), 404
    return jsonify({"ok": True, "client": c})


# ============================================================
#  週次メール通知
# ============================================================

@app.route("/settings/notifications")
def notify_settings_page():
    inv = _load_inventory()
    return render_template("notify.html", inv=inv, settings=notifications.public_settings())


@app.route("/settings/thresholds")
def thresholds_page():
    inv = _load_inventory()
    return render_template("thresholds.html", inv=inv,
                           th=thresholds.get(), defaults=thresholds.DEFAULTS,
                           limits=thresholds.LIMITS)


@app.route("/api/thresholds", methods=["GET", "POST"])
def api_thresholds():
    if request.method == "GET":
        return jsonify(thresholds.get())
    if DEMO_MODE:
        return jsonify({"ok": False, "error": "デモ環境ではしきい値の変更は無効です"}), 403
    data = request.get_json(silent=True) or {}
    cur = thresholds.save(data)
    return jsonify({"ok": True, "thresholds": cur})


@app.route("/settings/integration")
def integration_page():
    """改善コックピット（UX-Testing-Tools）との連携設定。未設定が既定＝連携なしで通常動作。"""
    inv = _load_inventory()
    # 設定画面を開いた時点で連携キーを用意する（未発行のままだと書き込みAPIは常に拒否される）
    try:
        tok = integration.ensure_token()
    except Exception:
        tok = ""
    try:
        ext_count = len(external_events.load())
    except Exception:
        ext_count = 0
    return render_template("integration.html", inv=inv,
                           cockpit_url=integration.cockpit_url(),
                           from_env=integration.cockpit_url_from_env(),
                           token=tok, token_from_env=integration.token_from_env(),
                           ext_count=ext_count,
                           self_url=f"http://127.0.0.1:{SERVER_PORT}")


@app.route("/api/integration/cockpit", methods=["GET", "POST"])
def api_integration_cockpit():
    if request.method == "GET":
        return jsonify({"cockpit_url": integration.cockpit_url(),
                        "from_env": integration.cockpit_url_from_env()})
    if DEMO_MODE:
        return jsonify({"ok": False, "error": "デモ環境では連携先の保存は無効です"}), 403
    if integration.cockpit_url_from_env():
        return jsonify({"ok": False,
                        "error": "環境変数 COCKPIT_URL が優先されているため、画面からは変更できません"}), 409
    data = request.get_json(silent=True) or {}
    raw = str(data.get("cockpit_url") or "").strip()
    if raw and integration.normalize_url(raw) is None:
        return jsonify({"ok": False,
                        "error": "http:// または https:// で始まるURLを入れてください"}), 400
    saved = integration.save_cockpit_url(raw)
    return jsonify({"ok": True, "cockpit_url": saved})


@app.route("/api/property/<pid>/reliability")
def api_property_reliability(pid: str):
    """姉妹ツール向け: このプロパティの「数字を信用してよい期間」。認証なし・読み取り専用。

    計測設定の履歴を持っているのは管理システムだけなので、相手側では作れない情報。
    前後比較・月次レポート・A/Bの検出力判定が、壊れていた期間の数字を使わないために読む。

    ?start=YYYY-MM-DD&end=YYYY-MM-DD を付けると、その窓を使ってよいかを判定して返す
    （ok / unreliable / **unknown**。変化ログがその期間まで遡れていなければ unknown で、
    「問題なし」とは言わない）。
    """
    if not _safe_id(pid):
        return jsonify({"error": "invalid property id"}), 404
    # ここは filter_excluded を通さない。監視から外したプロパティでも、
    # 「その期間に計測が壊れていたか」という事実は変わらないため
    # （通知を止めたことと、数字を信用してよいかは別の話）。
    try:
        events = changes_mod.load_log(limit=changes_mod.MAX_LOG_ENTRIES)
    except Exception:
        events = []

    start = request.args.get("start")
    end = request.args.get("end")
    if start or end:
        win = reliability.default_window()
        out = reliability.judge_window(events, pid, start or win["start"], end or win["end"])
        return jsonify({"property_id": pid, **out})
    return jsonify({"property_id": pid, **reliability.build(events, pid)})


@app.route("/api/integration/token/rotate", methods=["POST"])
def api_integration_token_rotate():
    if DEMO_MODE:
        return jsonify({"ok": False, "error": "デモ環境では無効です"}), 403
    if integration.token_from_env():
        return jsonify({"ok": False,
                        "error": "環境変数 COCKPIT_TOKEN が優先されているため作り直せません"}), 409
    return jsonify({"ok": True, "token": integration.rotate_token()})


@app.route("/api/external_events", methods=["DELETE"])
def api_external_events_clear():
    if DEMO_MODE:
        return jsonify({"ok": False, "error": "デモ環境では無効です"}), 403
    return jsonify({"ok": True, "deleted": external_events.delete_source("cockpit")})


@app.route("/api/external_events", methods=["POST"])
def api_external_events():
    """改善コックピットから施策・診断の実施日を受け取る。**書き込みなので連携キーが要る。**

    KPIが動いたときに「施策の効果か、計測設定が変わったせいか」を切り分けるための材料で、
    受け取った内容は変化ログと同じ時間軸に並べて表示する。

    こちらから取りに行かないので、相手が落ちていても本ツールには影響しない。
    """
    if DEMO_MODE:
        return jsonify({"ok": False, "error": "デモ環境では受け取りを無効にしています"}), 403
    given = request.headers.get("X-Integration-Token") or ""
    if not integration.check_token(given):
        # キー未発行と不一致を区別して返す（相手側の「直し方」が変わるため）
        if not integration.token():
            return jsonify({"ok": False, "error": "連携キーが未発行です",
                            "hint": "管理システムの ⚙ →「改善コックピット連携」を一度開いてください。"}), 401
        return jsonify({"ok": False, "error": "連携キーが一致しません",
                        "hint": "管理システムの設定画面でキーを確認し直してください。"}), 401
    body = request.get_json(silent=True) or {}
    events = body.get("events", body if isinstance(body, list) else None)
    result = external_events.record(events)
    if result.get("error"):
        return jsonify({"ok": False, **result}), 400
    return jsonify({"ok": True, **result})


@app.route("/api/integration/cockpit/test", methods=["POST"])
def api_integration_cockpit_test():
    """改善コックピットの /api/health に繋がるかだけ確かめる。

    応答本文はそのまま返さない（相手の health にはローカルのDBパス等が含まれるため、
    status と version だけ拾う）。失敗は「直し方」つきの日本語で返す。
    """
    data = request.get_json(silent=True) or {}
    url = integration.normalize_url(data.get("cockpit_url")) or integration.cockpit_url()
    if not url:
        return jsonify({"ok": False, "error": "URLが未入力です",
                        "hint": "改善コックピットをブラウザで開いたときのアドレスを入れてください。"})
    import urllib.error
    import urllib.request
    endpoint = f"{url}/api/health"
    try:
        req = urllib.request.Request(endpoint, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read(65536) or b"{}")
    except urllib.error.HTTPError as e:
        return jsonify({"ok": False, "error": f"{endpoint} が HTTP {e.code} を返しました",
                        "hint": "URLの綴り（ポート番号を含む）を確認してください。"})
    except urllib.error.URLError as e:
        return jsonify({"ok": False, "error": f"{endpoint} に接続できません（{str(e.reason)[:80]}）",
                        "hint": "改善コックピットが起動しているか、ポート番号が合っているかを確認してください。"})
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}",
                        "hint": "URLがJSONを返す改善コックピットのものか確認してください。"})
    if not isinstance(body, dict) or body.get("status") != "ok":
        return jsonify({"ok": False, "error": f"{endpoint} の応答が想定と違います",
                        "hint": "改善コックピット以外のURLを指していないか確認してください。"})
    # URLの取り違えを弾く。app 名札が無い応答は古い改善コックピットの可能性があるので通す
    # （相手を新しい版に上げないと繋がらない、という状態を作らない）。
    app_name = str(body.get("app") or "")
    if app_name == "analytics-inventory":
        return jsonify({"ok": False, "error": "このツール自身（GA4/GTM管理システム）を指しています",
                        "hint": "改善コックピットのURL（既定では :3000）を入れてください。"})
    if app_name and app_name != "kaizen-cockpit":
        return jsonify({"ok": False, "error": f"別のアプリ（{app_name[:40]}）を指しています",
                        "hint": "改善コックピットのURLを入れてください。"})
    return jsonify({"ok": True, "app": "改善コックピット", "version": body.get("version"),
                    "identified": bool(app_name)})


@app.route("/api/notify/settings", methods=["GET", "POST"])
def api_notify_settings():
    if request.method == "GET":
        return jsonify(notifications.public_settings())
    if DEMO_MODE:
        return jsonify({"ok": False, "error": "デモ環境では通知設定の保存は無効です"}), 403
    data = request.get_json(silent=True) or {}
    to = data.get("to")
    if isinstance(to, str):
        data["to"] = [x.strip() for x in to.replace(";", ",").split(",") if x.strip()]
    try:
        data["weekday"] = int(data.get("weekday", 0))
        data["hour"] = int(data.get("hour", 9))
        data["smtp_port"] = int(data.get("smtp_port", 587))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "weekday/hour/smtp_portは数値で指定してください"}), 400
    notifications.save_settings(data)
    return jsonify({"ok": True, "settings": notifications.public_settings()})


@app.route("/api/notify/test", methods=["POST"])
def api_notify_test():
    if DEMO_MODE:
        return jsonify({"ok": False, "error": "デモ環境では通知の送信は無効です"}), 403
    data = request.get_json(silent=True) or {}
    channel = data.get("channel")  # "email" | "slack" | "webhook" | None(=全チャネル)
    s = notifications.load_settings()
    summary = notifications.build_summary(_load_inventory())
    base_url = s.get("base_url") or ""

    if channel == "slack":
        result = notifications.send_slack(summary, s, base_url=base_url, test=True)
    elif channel == "webhook":
        result = notifications.send_webhook(summary, s, base_url=base_url, test=True)
    elif channel == "email":
        html = notifications.render_html(summary, base_url=base_url)
        result = notifications.send_email("[テスト] 📊 週次サマリー", html, settings=s)
    else:
        result = notifications.send_weekly(_load_inventory, force=True, test=True)
    status = 200 if result.get("ok") else 400
    return jsonify(result), status


@app.route("/api/notify/slack_preview")
def api_notify_slack_preview():
    summary = notifications.build_summary(_load_inventory())
    s = notifications.load_settings()
    return jsonify(notifications.build_slack_blocks(summary, base_url=s.get("base_url") or "", test=True))


@app.route("/api/notify/preview")
def api_notify_preview():
    summary = notifications.build_summary(_load_inventory())
    s = notifications.load_settings()
    html = notifications.render_html(summary, base_url=s.get("base_url") or "")
    return Response(html, mimetype="text/html; charset=utf-8")


# 心拍が途絶えてから「異常終了した」とみなすまでの時間（秒）。
# indexer は進捗ログのたびにロックを更新するので、生きていれば必ず心拍がある。
INDEXER_HEARTBEAT_TIMEOUT_SEC = 15 * 60


def _indexer_running() -> bool:
    """ロックファイルの**心拍**で実行中かを判定する（psutil 非依存）。

    indexer は収集中、ログを出すたびにロックを更新する。心拍が
    INDEXER_HEARTBEAT_TIMEOUT_SEC 途絶えていたら異常終了とみなし、
    放置されたロックで再収集が永久にできなくなるのを防ぐ。

    **開始からの経過時間では判定しない。** 以前は「90分より古いロックは無効」と
    していたため、アカウント追加などで収集が90分を超えると、まだ動いている最中に
    「完了した」と表示され、再収集を押せば二重起動して
    inventory.json / details を壊せる状態だった。
    """
    from config import INDEXER_LOCK_PATH
    if not INDEXER_LOCK_PATH.exists():
        return False
    try:
        age = datetime.now().timestamp() - INDEXER_LOCK_PATH.stat().st_mtime
        return age < INDEXER_HEARTBEAT_TIMEOUT_SEC
    except Exception:
        return False


@app.route("/refresh", methods=["POST"])
def refresh():
    if DEMO_MODE:
        return jsonify({"status": "demo",
                        "message": "デモ環境ではデータ再収集は無効です"}), 403
    # Guard against double-launch: concurrent indexers would write the same
    # inventory.json / details files and corrupt the data.
    if _indexer_running():
        return jsonify({"status": "already_running",
                        "message": "データ収集が既に実行中です"}), 409
    emails = request.form.getlist("email")
    if _INDEXER_LOG.exists():
        _INDEXER_LOG.write_text("", encoding="utf-8")
    args = [sys.executable, "indexer.py"] + emails
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    with open(_INDEXER_LOG, "ab") as log:
        subprocess.Popen(args, cwd=str(Path(__file__).parent),
                         stdout=log, stderr=subprocess.STDOUT, env=env)
    return jsonify({"status": "started", "emails": emails or "all"})


@app.route("/refresh/status")
def refresh_status():
    import re
    inv = _load_inventory()
    log_lines = []
    log_tail = ""
    log_first_ts = None
    log_last_ts = None
    done_props = 0
    total_props_estimate = inv.get("property_count") or 0
    expected_from_log = 0
    current_property = None
    current_email = None

    if _INDEXER_LOG.exists():
        try:
            log_lines = _INDEXER_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
            log_tail = "\n".join(log_lines[-20:])
        except Exception as e:
            log_tail = f"(log read error: {e})"

    # Parse progress from log
    ts_re = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})\]")
    prop_re = re.compile(r"^\[\d{2}:\d{2}:\d{2}\]\s+property\s+(\d+)\s+'(.*?)'")
    account_props_re = re.compile(r"account\s+\d+\s+.+:\s*(\d+)\s+props")
    email_re = re.compile(r"^\[\d{2}:\d{2}:\d{2}\]\s+===\s+(\S+)\s+===")
    for ln in log_lines:
        m = ts_re.match(ln)
        if m:
            log_last_ts = m.groups()
            if log_first_ts is None:
                log_first_ts = m.groups()
        pm = prop_re.search(ln)
        if pm:
            done_props += 1
            current_property = f"{pm.group(1)} '{pm.group(2)}'"
        ap = account_props_re.search(ln)
        if ap:
            expected_from_log += int(ap.group(1))
        em = email_re.match(ln)
        if em:
            current_email = em.group(1)

    if expected_from_log > total_props_estimate:
        total_props_estimate = expected_from_log

    elapsed_sec = None
    eta_sec = None
    rate = None
    if log_first_ts and log_last_ts:
        f = int(log_first_ts[0]) * 3600 + int(log_first_ts[1]) * 60 + int(log_first_ts[2])
        l = int(log_last_ts[0]) * 3600 + int(log_last_ts[1]) * 60 + int(log_last_ts[2])
        elapsed_sec = (l - f) % 86400
        if done_props > 5 and elapsed_sec > 0:
            rate = done_props / elapsed_sec
            remaining = max(0, total_props_estimate - done_props)
            if rate > 0:
                eta_sec = int(remaining / rate)

    running = _indexer_running()

    pct = round(done_props / total_props_estimate * 100, 1) if total_props_estimate else 0
    return jsonify({
        "running": running,
        "last_generated_at": inv.get("generated_at"),
        "property_count": inv.get("property_count"),
        "error_count": inv.get("error_count"),
        "done_properties": done_props,
        "total_estimate": total_props_estimate,
        "progress_pct": pct,
        "elapsed_sec": elapsed_sec,
        "eta_sec": eta_sec,
        "rate_per_min": round(rate * 60, 1) if rate else None,
        "current_property": current_property,
        "current_email": current_email,
        "log_tail": log_tail,
    })


# 週次メール通知スケジューラ（設定が無効なら何もしないアイドルスレッド）
notifications.start_scheduler(_load_inventory)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=SERVER_PORT, debug=False)
