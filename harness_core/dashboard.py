"""Read-only control dashboard: one self-contained HTML file built from the engine DB.

The page loads nothing from the network (a Content-Security-Policy blocks it),
and every name or title from the database is inserted as text, never as markup.
It shows what the engine has recorded; it does not check any live system.
"""
import json
import os
import tempfile
from pathlib import Path

from . import states as S

EVENT_LIMIT = 20


def _event_summary(kind, p):
    if kind == "registry.load":
        return f"등록부 불러오기: 사업 {len(p.get('registry', {}).get('units', []))}개"
    if kind == "task.add":
        return f"#{p.get('id')} 추가: {p.get('key')}"
    if kind == "task.assign":
        return f"#{p.get('task')} 담당: {p.get('from') or '없음'} → {p.get('to') or '없음'}"
    if kind == "task.group":
        return f"#{p.get('task')} 묶음: {p.get('from') or '없음'} → {p.get('to') or '없음'}"
    if kind == "task.move":
        return f"#{p.get('task')} 상태: {p.get('from')} → {p.get('to')}"
    if kind == "evidence.add":
        return f"#{p.get('task')} 증거 추가: {p.get('kind')}"
    if kind == "approval.add":
        return f"#{p.get('task')} 승인: {p.get('scope')} ({p.get('role')})"
    if kind == "metric.add":
        return f"지표 추가: {p.get('unit')}:{p.get('key')}"
    if kind == "observation.add":
        return f"지표 기록: #{p.get('metric')} {p.get('basis')} {p.get('period_end')}"
    return kind


def collect(h, generated_at=None):
    """Gather everything the page shows. Only reads from the database."""
    from . import __version__
    tasks = []
    for t in h.tasks():
        g = h.gates(t["id"])
        tasks.append({
            "id": t["id"], "key": t["key"], "unit": t["unit_id"], "title": t["title"],
            "assignee": t["assignee"], "group": t["group_name"], "state": t["state"], "reason": t["reason"],
            "updated_at": t["updated_at"], "evidence": len(h.evidence(t["id"])),
            "approvals": len(h.approvals(t["id"])),
            "gates_ok": sum(1 for x in g["gates"] if x["ok"]), "release_ready": g["release_ready"],
        })
    events = []
    for r in h.db.execute("SELECT id, at, actor, kind, payload FROM events ORDER BY id DESC LIMIT ?", (EVENT_LIMIT,)):
        events.append({"id": r["id"], "at": r["at"], "actor": r["actor"], "kind": r["kind"],
                       "summary": _event_summary(r["kind"], json.loads(r["payload"]))})
    audit = h.audit_verify()
    return {
        "engine_version": __version__,
        "generated_at": generated_at or h._clock(),
        "mode": h.get_meta("mode"),
        "live_check_performed": False,
        "audit": {"ok": audit["ok"], "events": audit["events"], "head": audit.get("head"),
                  "broken_at_event": audit.get("broken_at_event"), "mismatches": audit.get("mismatches", [])},
        "states": list(S.STATES),
        "gates": [{"id": gid, "rule": rule} for gid, _name, rule in S.GATES],
        "policy": h.get_meta("policy", {}),
        "units": h.units(),
        "tasks": tasks,
        "events": events,
        "ledger": h.ledger(),
        "spend": h.spend_check(),
    }


def _json_for_script(data):
    """JSON that cannot end the <script> element it sits in."""
    text = json.dumps(data, ensure_ascii=False, sort_keys=True)
    for a, b in (("&", "\\u0026"), ("<", "\\u003c"), (">", "\\u003e"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        text = text.replace(a, b)
    return text


def render_html(data):
    return _PAGE.replace("/*__HARNESS_DATA__*/", _json_for_script(data), 1)


def write_dashboard(h, out_path):
    data = collect(h)
    html = render_html(data)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out.parent, prefix=".dashboard-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(html)
    os.replace(tmp, out)
    return {"out": str(out), "tasks": len(data["tasks"]), "units": len(data["units"]),
            "audit_ok": data["audit"]["ok"], "bytes": len(html.encode("utf-8"))}


_PAGE = r"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:">
<meta name="referrer" content="no-referrer">
<title>HARNESS 전체 관제판</title>
<style>
.viz-root {
  color-scheme: light;
  --page: #f9f9f9; --surface: #ffffff; --ink: #191919; --ink-2: #666666;
  --grid: #e7e7e7; --axis: #c2c2c2; --border: rgba(11,11,11,0.10);
  --bar: #257de0; --bar-hover: #1b64be; --track: #cce3fd;
  --good: #0aac23; --warning: #fbb315; --critical: #dc3c3d; --good-text: #006c10;
  --h1: #b6d5f8; --h2: #84b9f3; --h3: #338ced; --h4: #1b64be; --h5: #0e3d7e;
  --h1-ink: #191919; --h2-ink: #191919; --h3-ink: #191919; --h4-ink: #ffffff; --h5-ink: #ffffff;
  --wash: rgba(37,125,224,0.08);
}
@media (prefers-color-scheme: dark) {
  :root:where(:not([data-theme="light"])) .viz-root {
    color-scheme: dark;
    --page: #0b0b0b; --surface: #191919; --ink: #efefef; --ink-2: #9c9c9c;
    --grid: #303030; --axis: #474747; --border: rgba(255,255,255,0.10);
    --bar: #338ced; --bar-hover: #6aabf1; --track: #0e3d7e;
    --good-text: #53c556;
    --h1: #0e3d7e; --h2: #1757ac; --h3: #257de0; --h4: #6aabf1; --h5: #b6d5f8;
    --h1-ink: #ffffff; --h2-ink: #ffffff; --h3-ink: #0b0b0b; --h4-ink: #0b0b0b; --h5-ink: #0b0b0b;
    --wash: rgba(51,140,237,0.14);
  }
}
:root[data-theme="dark"] .viz-root {
  color-scheme: dark;
  --page: #0b0b0b; --surface: #191919; --ink: #efefef; --ink-2: #9c9c9c;
  --grid: #303030; --axis: #474747; --border: rgba(255,255,255,0.10);
  --bar: #338ced; --bar-hover: #6aabf1; --track: #0e3d7e;
  --good-text: #53c556;
  --h1: #0e3d7e; --h2: #1757ac; --h3: #257de0; --h4: #6aabf1; --h5: #b6d5f8;
  --h1-ink: #ffffff; --h2-ink: #ffffff; --h3-ink: #0b0b0b; --h4-ink: #0b0b0b; --h5-ink: #0b0b0b;
  --wash: rgba(51,140,237,0.14);
}
* { box-sizing: border-box; }
html, body { margin: 0; }
.viz-root {
  min-height: 100vh; background: var(--page); color: var(--ink);
  font-family: system-ui, -apple-system, "Segoe UI", "Apple SD Gothic Neo", "Malgun Gothic", "Noto Sans KR", sans-serif;
  font-size: 14px; line-height: 1.5; padding: 24px clamp(12px, 3vw, 40px) 48px;
}
.wrap { max-width: 1200px; margin: 0 auto; }
h1 { font-size: 22px; margin: 0; font-weight: 650; }
h2 { font-size: 16px; margin: 0 0 4px; font-weight: 650; }
.sub, .cap { color: var(--ink-2); margin: 0; }
.cap { font-size: 13px; margin-bottom: 12px; }
.top { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; flex-wrap: wrap; margin-bottom: 12px; }
button, select, input {
  font: inherit; color: var(--ink); background: var(--surface);
  border: 1px solid var(--border); border-radius: 8px; padding: 6px 10px;
}
button { cursor: pointer; }
button:hover, select:hover, input:hover { background: var(--wash); }
:focus-visible { outline: 2px solid var(--bar); outline-offset: 2px; }
.notice {
  margin: 0 0 16px; padding: 10px 14px; border-radius: 10px; background: var(--surface);
  border: 1px solid var(--border); color: var(--ink);
}
.card {
  background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px;
}
.system { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px; margin-bottom: 20px; }
.system .card { padding: 12px 16px; }
.k { color: var(--ink-2); font-size: 13px; }
.v { font-weight: 600; }
details > summary { cursor: pointer; color: var(--ink-2); font-size: 13px; margin-top: 6px; }
details[open] > summary { margin-bottom: 8px; }
.filters {
  position: sticky; top: 0; z-index: 5; display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
  padding: 10px 0; background: var(--page); border-bottom: 1px solid var(--grid); margin-bottom: 8px;
}
.filters label { display: flex; flex-direction: column; font-size: 12px; color: var(--ink-2); gap: 2px; }
.filters input { min-width: 180px; }
.filters select { max-width: 280px; }
.filters .reset { align-self: flex-end; }
.count-line { color: var(--ink-2); margin: 0 0 16px; }
.kpis { display: grid; grid-template-columns: minmax(260px, 1.4fr) repeat(auto-fit, minmax(130px, 1fr)); gap: 12px; margin-bottom: 20px; }
.hero .label, .tile .label { color: var(--ink-2); font-size: 13px; }
.hero .value { font-size: 52px; font-weight: 650; line-height: 1.1; }
.hero .of { font-size: 20px; color: var(--ink-2); font-weight: 500; }
.tile .value { font-size: 28px; font-weight: 650; line-height: 1.2; }
.meter { height: 8px; border-radius: 4px; background: var(--track); margin-top: 10px; overflow: hidden; }
.meter > span { display: block; height: 100%; background: var(--bar); border-radius: 4px; }
.grid2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 12px; margin-bottom: 20px; }
section.card, figure.card { margin: 0 0 20px; }
.grid2 figure.card { margin: 0; }
.bars { display: flex; flex-direction: column; gap: 2px; border-left: 1px solid var(--axis); }
.bar-row {
  display: grid; grid-template-columns: 96px 1fr 44px; align-items: center; gap: 8px;
  padding: 5px 0 5px 0; border-radius: 6px; cursor: default;
}
.bar-row:hover, .bar-row:focus-visible { background: var(--wash); }
.bar-row .name { font-size: 13px; padding-left: 8px; overflow-wrap: anywhere; }
.bar-row .track { height: 16px; position: relative; }
.bar-row .fill { height: 16px; background: var(--bar); border-radius: 0 4px 4px 0; min-width: 0; }
.bar-row:hover .fill, .bar-row:focus-visible .fill { background: var(--bar-hover); }
.bar-row .num { font-variant-numeric: tabular-nums; text-align: right; font-weight: 600; }
.bar-row.zero .num { color: var(--ink-2); font-weight: 400; }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--grid); vertical-align: top; }
th { color: var(--ink-2); font-weight: 600; white-space: nowrap; }
td.n, th.n { text-align: right; font-variant-numeric: tabular-nums; }
.scroll { overflow-x: auto; position: relative; }
.heat td.cell { text-align: center; min-width: 56px; padding: 4px 2px; }
.hc {
  display: inline-block; min-width: 40px; padding: 2px 6px; border-radius: 4px;
  font-variant-numeric: tabular-nums; font-weight: 600;
}
.hc:hover, .hc:focus-visible { outline: 2px solid var(--ink); outline-offset: 1px; }
.hc.b1 { background: var(--h1); color: var(--h1-ink); }
.hc.b2 { background: var(--h2); color: var(--h2-ink); }
.hc.b3 { background: var(--h3); color: var(--h3-ink); }
.hc.b4 { background: var(--h4); color: var(--h4-ink); }
.hc.b5 { background: var(--h5); color: var(--h5-ink); }
.heat th.state { text-align: center; }
.scale { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; font-size: 12px; color: var(--ink-2); margin-top: 10px; }
.scale .sw { display: inline-block; width: 14px; height: 14px; border-radius: 3px; vertical-align: -2px; margin-right: 4px; }
.chip { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.ico {
  display: inline-grid; place-items: center; width: 16px; height: 16px; border-radius: 50%;
  font-size: 11px; font-weight: 700; line-height: 1; flex: none;
}
.ico.good { background: var(--good); color: #ffffff; }
.ico.warning { background: var(--warning); color: #0b0b0b; }
.ico.critical { background: var(--critical); color: #ffffff; }
.ico.neutral { background: transparent; color: var(--ink-2); border: 1.5px solid var(--ink-2); }
.key { color: var(--ink-2); font-size: 12px; overflow-wrap: anywhere; }
.reason { color: var(--ink-2); font-size: 12px; }
.sortbtn { border: 0; background: transparent; padding: 0; color: var(--ink-2); font-weight: 600; }
.sortbtn:hover { background: transparent; color: var(--ink); }
.groups { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 10px; }
.group { border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }
.group .gname { font-weight: 650; }
.empty { color: var(--ink-2); padding: 12px 0; }
.policy-list, .gate-list { margin: 0; padding-left: 18px; }
.policy-list li, .gate-list li { margin: 2px 0; }
#tip {
  position: fixed; pointer-events: none; z-index: 20; display: none; max-width: 280px;
  background: var(--surface); color: var(--ink); border: 1px solid var(--border); border-radius: 8px;
  padding: 8px 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.18); font-size: 13px;
}
#tip .tv { font-weight: 700; font-size: 15px; }
#tip .tl { color: var(--ink-2); }
footer { color: var(--ink-2); font-size: 12px; margin-top: 24px; }
.basis { display: inline-block; font-size: 11px; padding: 0 6px; border-radius: 9px; border: 1px solid var(--axis); color: var(--ink-2); margin-left: 4px; }
.better { color: var(--good-text); font-weight: 600; }
.worse { color: var(--ink); font-weight: 600; }
.spark polyline { fill: none; stroke: var(--bar); stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
.spark circle { fill: var(--bar); stroke: var(--surface); stroke-width: 2; }
.val { font-variant-numeric: tabular-nums; font-weight: 600; }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
@media (max-width: 640px) { .kpis { grid-template-columns: 1fr 1fr; } .hero { grid-column: 1 / -1; } .bar-row { grid-template-columns: 80px 1fr 40px; } }
</style>
</head>
<body>
<div class="viz-root">
<div class="wrap">
  <header class="top">
    <div>
      <h1>HARNESS 전체 관제판</h1>
      <p class="sub" id="meta-line"></p>
    </div>
    <button type="button" id="theme" aria-label="화면 밝기 바꾸기">화면: 자동</button>
  </header>
  <p class="notice" role="note">ⓘ 이 화면은 중앙 관제 엔진에 <b>기록된 내용</b>을 보여줍니다. 실제 사이트·PC·AI를 직접 점검한 결과가 아닙니다.
    ‘미확인’은 보고만 있고 증거가 아직 없는 상태이며, 완료로 읽으면 안 됩니다.</p>

  <section class="system" aria-label="시스템 상태 (필터와 무관)">
    <div class="card" id="audit-card"></div>
    <div class="card" id="policy-card"></div>
    <div class="card" id="gate-card"></div>
    <div class="card" id="spend-card"></div>
    <div class="card" id="event-card"></div>
  </section>

  <form class="filters" id="filters" aria-label="필터 (아래 모든 내용에 적용)">
    <label>사업<select id="f-unit"></select></label>
    <label>담당<select id="f-assignee"></select></label>
    <label>묶음<select id="f-group"></select></label>
    <label>상태<select id="f-state"></select></label>
    <label>검색<input id="f-q" type="search" placeholder="할 일 이름·키·사유"></label>
    <button type="button" class="reset" id="f-reset">초기화</button>
  </form>
  <p class="count-line" id="count-line" aria-live="polite"></p>

  <section class="kpis" id="kpis" aria-label="핵심 숫자"></section>

  <div class="grid2">
    <figure class="card" id="state-fig">
      <h2>상태별 할 일</h2>
      <p class="cap">진행 순서대로 나열. 검증 완료까지 가려면 실제 실행 증거와 독립 검수가 필요합니다.</p>
      <div id="state-chart"></div>
    </figure>
    <figure class="card" id="assignee-fig">
      <h2>담당별 할 일</h2>
      <p class="cap">많은 순. 막대에 올리면 상태 구성이 보입니다.</p>
      <div id="assignee-chart"></div>
    </figure>
  </div>

  <section class="card" aria-labelledby="g-h">
    <h2 id="g-h">lane 묶음</h2>
    <p class="cap">이름이 같은 lane끼리 묶은 것. 막대는 묶음 안에서 검증 완료된 비율입니다.</p>
    <div id="groups"></div>
  </section>

  <section class="card" aria-labelledby="u-h">
    <h2 id="u-h">사업별 상태</h2>
    <p class="cap">칸의 숫자는 할 일 개수, 색이 진할수록 많습니다. 빈칸은 0입니다.</p>
    <div class="scroll" id="units"></div>
    <div class="scale" id="scale" aria-hidden="true"></div>
  </section>

  <section class="card" aria-labelledby="l-h">
    <h2 id="l-h">성장 지표 장부</h2>
    <p class="cap">성장은 <b>실측·정산</b> 값으로만 계산합니다. 보고(증거 없음)·예상 값은 오른쪽에 따로 둡니다. 이 표에는 사업 필터와 검색만 적용됩니다.</p>
    <p class="count-line" id="ledger-line"></p>
    <div class="scroll" id="ledger"></div>
    <p class="k" id="ledger-missing"></p>
  </section>

  <section class="card" aria-labelledby="t-h">
    <h2 id="t-h">할 일 목록</h2>
    <p class="cap">머리글을 누르면 정렬됩니다. 릴리스 조건은 7개(G1~G7) 중 충족한 개수입니다.</p>
    <div class="scroll" id="tasks"></div>
  </section>

  <footer id="footer"></footer>
</div>
<div id="tip" role="status"></div>
</div>
<script type="application/json" id="harness-data">/*__HARNESS_DATA__*/</script>
<script>
(function () {
  "use strict";
  var D = JSON.parse(document.getElementById("harness-data").textContent);
  var NONE = "__none__";
  var STATE_KO = {
    PREPARED: "준비됨", TESTED_SYNTHETIC: "모의 시험 통과", INSTALLED_REPORTED: "설치 보고됨",
    EXECUTED: "실행됨", VERIFIED: "검증 완료", BLOCKED: "막힘", UNKNOWN: "미확인"
  };
  var STATE_SHORT = {
    PREPARED: "준비", TESTED_SYNTHETIC: "모의시험", INSTALLED_REPORTED: "설치보고",
    EXECUTED: "실행", VERIFIED: "검증", BLOCKED: "막힘", UNKNOWN: "미확인"
  };
  var STATE_ICON = {
    VERIFIED: ["good", "✓"], BLOCKED: ["critical", "✕"], UNKNOWN: ["warning", "?"]
  };
  var POLICY_KO = {
    no_paid_calls: "유료 호출 금지", no_unapproved_api_calls: "승인 안 된 API 호출 금지",
    no_credential_collection: "자격 증명 수집 금지", no_external_publication: "외부 발행 금지",
    no_privilege_escalation: "권한 상승 금지", no_company_data_external_upload: "회사 자료 외부 업로드 금지",
    no_naver_business: "네이버 사업 중단", preserve_originals: "원본 보존",
    preserve_schedules: "기존 일정 보존"
  };
  var GATE_KO = {
    G1: "같은 실행의 입력·실행·출력·종료 코드", G2: "독립 검수", G3: "실제 경로와 비밀 아닌 manifest 해시",
    G4: "승인된 계정, 추가 비용 0", G5: "중복 없음", G6: "백업과 롤백", G7: "소유자 승인"
  };
  var MODE_KO = { HOLD_READ_ONLY: "보류·읽기 전용" };
  var BASIS_KO = { estimate: "예상", reported: "보고", actual: "실측", settled: "정산" };
  var BINS = [[1, 1, "1"], [2, 3, "2–3"], [4, 7, "4–7"], [8, 15, "8–15"], [16, Infinity, "16+"]];

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }
  function add(parent) { for (var i = 1; i < arguments.length; i++) if (arguments[i]) parent.appendChild(arguments[i]); return parent; }
  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); return node; }
  function fmtTime(iso) {
    if (!iso) return "";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    return d.toLocaleString("ko-KR", { timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit",
                                        hour: "2-digit", minute: "2-digit", hour12: false }) + " KST";
  }
  function num(n) { return Number(n).toLocaleString("ko-KR"); }
  function pct(n, total) { return total ? Math.round(n * 1000 / total) / 10 + "%" : "0%"; }
  function stateChip(s) {
    var c = el("span", "chip"), ic = STATE_ICON[s];
    var i = el("span", "ico " + (ic ? ic[0] : "neutral"), ic ? ic[1] : "");
    i.setAttribute("aria-hidden", "true");
    return add(c, i, el("span", null, STATE_KO[s] || s));
  }
  function assigneeLabel(a) { return a ? a : "담당 없음"; }
  // Maps keyed by names from the database: no prototype, so a name like "constructor" is just a key.
  function dict() { return Object.create(null); }

  // Business units (H01...) first, then portfolio extensions; each in id order.
  D.units.sort(function (a, b) {
    var ka = a.kind === "unit" ? 0 : 1, kb = b.kind === "unit" ? 0 : 1;
    return ka - kb || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0);
  });
  var unitById = dict();
  D.units.forEach(function (u) { unitById[u.id] = u; });
  function reasonKo(r) {
    var m = /^imported; reported state '([^']*)' not independently verified$/.exec(r || "");
    return m ? "원본 보고 상태 '" + m[1] + "' · 아직 독립 확인 안 됨" : r;
  }

  // ---------- tooltip ----------
  var tip = document.getElementById("tip");
  function showTip(target, lines, ev) {
    clear(tip);
    add(tip, el("div", "tv", lines[0]));
    for (var i = 1; i < lines.length; i++) add(tip, el("div", "tl", lines[i]));
    tip.style.display = "block";
    var x, y;
    if (ev && ev.clientX !== undefined) { x = ev.clientX + 14; y = ev.clientY + 14; }
    else { var r = target.getBoundingClientRect(); x = r.left + 20; y = r.bottom + 6; }
    var w = tip.offsetWidth, h = tip.offsetHeight;
    if (x + w > window.innerWidth - 8) x = Math.max(8, window.innerWidth - w - 8);
    if (y + h > window.innerHeight - 8) y = Math.max(8, y - h - 28);
    tip.style.left = x + "px"; tip.style.top = y + "px";
  }
  function hideTip() { tip.style.display = "none"; }
  function hoverable(node, linesFn) {
    node.tabIndex = 0;
    node.addEventListener("pointermove", function (ev) { showTip(node, linesFn(), ev); });
    node.addEventListener("pointerleave", hideTip);
    node.addEventListener("focus", function () { showTip(node, linesFn()); });
    node.addEventListener("blur", hideTip);
  }

  // ---------- system cards (not filtered) ----------
  function renderSystem() {
    var a = D.audit, card = document.getElementById("audit-card");
    add(card, el("div", "k", "기록 무결성 (해시 사슬 + 재생 대조)"));
    var line = el("div", "chip v");
    var i = el("span", "ico " + (a.ok ? "good" : "critical"), a.ok ? "✓" : "✕");
    i.setAttribute("aria-hidden", "true");
    add(line, i, el("span", null, a.ok ? "이상 없음" : "문제 발견"));
    add(card, line, el("div", "k", "기록 " + num(a.events) + "건" + (a.head ? " · 끝 해시 " + a.head.slice(0, 12) + "…" : "")));
    if (!a.ok) {
      var ul = el("ul", "policy-list");
      if (a.broken_at_event) add(ul, el("li", null, "사슬이 끊긴 기록: #" + a.broken_at_event));
      (a.mismatches || []).slice(0, 10).forEach(function (m) { add(ul, el("li", null, m)); });
      add(card, ul);
    }

    var pc = document.getElementById("policy-card"), keys = Object.keys(D.policy || {}).sort();
    var on = keys.filter(function (k) { return D.policy[k] === true; }).length;
    add(pc, el("div", "k", "운영 정책"), el("div", "v", keys.length + "개 중 " + on + "개 켜짐"));
    var det = el("details"), pl = el("ul", "policy-list");
    add(det, el("summary", null, "목록 보기"));
    keys.forEach(function (k) {
      var li = el("li", null, (D.policy[k] === true ? "켜짐 · " : "꺼짐 · ") + (POLICY_KO[k] ? POLICY_KO[k] + " " : ""));
      add(li, el("span", "key", "(" + k + ")"));
      add(pl, li);
    });
    add(pc, add(det, pl));

    var gc = document.getElementById("gate-card");
    var ready = D.tasks.filter(function (t) { return t.release_ready; }).length;
    add(gc, el("div", "k", "릴리스 조건"), el("div", "v", "7개 모두 충족한 할 일: " + ready + "개"));
    var gd = el("details"), gl = el("ol", "gate-list");
    add(gd, el("summary", null, "조건 보기"));
    D.gates.forEach(function (g) { add(gl, el("li", null, g.id + " " + (GATE_KO[g.id] || g.rule))); });
    add(gc, add(gd, gl));

    var sp = D.spend || { ok: true, costs_above_zero: [] }, scard = document.getElementById("spend-card");
    add(scard, el("div", "k", "추가 지출 0원 원칙"));
    var sl = el("div", "chip v");
    var si = el("span", "ico " + (sp.ok ? "good" : "critical"), sp.ok ? "✓" : "✕");
    si.setAttribute("aria-hidden", "true");
    add(sl, si, el("span", null, sp.ok ? "0원 넘는 지출 기록 없음" : "0원 넘는 지출 " + sp.costs_above_zero.length + "건"));
    add(scard, sl, el("div", "k", "예상 값은 제외하고 실측·정산·보고 기록을 확인"));
    if (!sp.ok) {
      var sul = el("ul", "policy-list");
      sp.costs_above_zero.slice(0, 10).forEach(function (c) {
        add(sul, el("li", null, c.metric + " " + num(c.value) + "원 (" + (BASIS_KO[c.basis] || c.basis) + ", " + c.period_end + ")"));
      });
      add(scard, sul);
    }

    var ec = document.getElementById("event-card");
    var last = D.events[0];
    add(ec, el("div", "k", "최근 기록"), el("div", "v", last ? fmtTime(last.at) : "없음"));
    if (last) add(ec, el("div", "k", last.summary));
    var ed = el("details"), tb = el("table"), th = el("thead"), hr = el("tr"), body = el("tbody");
    add(ed, el("summary", null, "최근 " + D.events.length + "건 보기"));
    ["시각", "누가", "내용"].forEach(function (h) { add(hr, el("th", null, h)); });
    D.events.forEach(function (e) {
      add(body, add(el("tr"), el("td", null, fmtTime(e.at)), el("td", null, e.actor), el("td", null, e.summary)));
    });
    add(ec, add(ed, add(el("div", "scroll"), add(tb, add(th, hr), body))));

    document.getElementById("meta-line").textContent =
      "생성 " + fmtTime(D.generated_at) + " · 엔진 v" + D.engine_version + " · 모드 " +
      (D.mode || "없음") + (MODE_KO[D.mode] ? " (" + MODE_KO[D.mode] + ")" : "");
    document.getElementById("footer").textContent =
      "HARNESS 중앙 관제 엔진 v" + D.engine_version + "이 DB를 읽기 전용으로 열어 만든 파일입니다. 실시간 점검: 하지 않음." +
      " 이 파일에는 비공개 사업 정보가 들어 있으니 공개된 곳에 올리지 마세요.";
  }

  // ---------- filters ----------
  var F = { unit: "", assignee: "", group: "", state: "", q: "" };
  function fillSelect(id, items) {
    var s = document.getElementById(id);
    add(s, (function () { var o = el("option", null, "전체"); o.value = ""; return o; })());
    items.forEach(function (it) { var o = el("option", null, it[1]); o.value = it[0]; add(s, o); });
  }
  function uniq(arr) { var seen = dict(), out = []; arr.forEach(function (x) { var k = x === null ? NONE : x; if (!seen[k]) { seen[k] = 1; out.push(x); } }); return out; }
  function setupFilters() {
    var unitsWithTasks = uniq(D.tasks.map(function (t) { return t.unit; }));
    fillSelect("f-unit", D.units.filter(function (u) { return unitsWithTasks.indexOf(u.id) >= 0; })
      .map(function (u) { return [u.id, u.id + " · " + u.name]; }));
    var assignees = uniq(D.tasks.map(function (t) { return t.assignee; })).sort(function (a, b) {
      if (a === null) return 1; if (b === null) return -1; return a < b ? -1 : a > b ? 1 : 0; });
    fillSelect("f-assignee", assignees.map(function (a) { return [a === null ? NONE : a, assigneeLabel(a)]; }));
    var groups = uniq(D.tasks.map(function (t) { return t.group; })).filter(function (g) { return g !== null; }).sort();
    var gitems = groups.map(function (g) { return [g, g]; });
    if (D.tasks.some(function (t) { return t.group === null; })) gitems.push([NONE, "묶음 없음"]);
    fillSelect("f-group", gitems);
    fillSelect("f-state", D.states.map(function (s) { return [s, STATE_KO[s] || s]; }));
    [["f-unit", "unit"], ["f-assignee", "assignee"], ["f-group", "group"], ["f-state", "state"]].forEach(function (p) {
      document.getElementById(p[0]).addEventListener("change", function (e) { F[p[1]] = e.target.value; render(); });
    });
    document.getElementById("f-q").addEventListener("input", function (e) { F.q = e.target.value.trim().toLowerCase(); render(); });
    document.getElementById("f-reset").addEventListener("click", function () {
      F = { unit: "", assignee: "", group: "", state: "", q: "" };
      ["f-unit", "f-assignee", "f-group", "f-state", "f-q"].forEach(function (id) { document.getElementById(id).value = ""; });
      render();
    });
    document.getElementById("filters").addEventListener("submit", function (e) { e.preventDefault(); });
  }
  function match(t) {
    if (F.unit && t.unit !== F.unit) return false;
    if (F.assignee && (t.assignee === null ? NONE : t.assignee) !== F.assignee) return false;
    if (F.group && (t.group === null ? NONE : t.group) !== F.group) return false;
    if (F.state && t.state !== F.state) return false;
    if (F.q) {
      var hay = (t.title + " " + t.key + " " + (t.reason || "")).toLowerCase();
      if (hay.indexOf(F.q) < 0) return false;
    }
    return true;
  }

  // ---------- charts ----------
  function countBy(ts, fn) { var m = dict(); ts.forEach(function (t) { var k = fn(t); m[k] = (m[k] || 0) + 1; }); return m; }
  function tableView(head, rows) {
    var d = el("details"), t = el("table"), th = el("thead"), tr = el("tr"), tb = el("tbody");
    add(d, el("summary", null, "표로 보기"));
    head.forEach(function (h, i) { add(tr, el("th", i ? "n" : null, h)); });
    rows.forEach(function (r) {
      var row = el("tr");
      r.forEach(function (c, i) { add(row, el("td", i ? "n" : null, c)); });
      add(tb, row);
    });
    return add(d, add(t, add(th, tr), tb));
  }
  function barChart(container, rows, total, label) {
    clear(container);
    if (!total) { add(container, el("p", "empty", "조건에 맞는 할 일이 없습니다.")); return; }
    var max = Math.max.apply(null, rows.map(function (r) { return r.value; })) || 1;
    var list = el("div", "bars");
    list.setAttribute("role", "list");
    list.setAttribute("aria-label", label);
    rows.forEach(function (r) {
      var row = el("div", "bar-row" + (r.value ? "" : " zero"));
      row.setAttribute("role", "listitem");
      row.setAttribute("aria-label", r.name + " " + r.value + "개");
      var track = el("div", "track"), fill = el("div", "fill");
      fill.style.width = (r.value / max * 100) + "%";
      add(track, fill);
      add(row, el("span", "name", r.name), track, el("span", "num", num(r.value)));
      hoverable(row, function () {
        return [num(r.value) + "개 (" + pct(r.value, total) + ")", r.name].concat(r.extra || []);
      });
      add(list, row);
    });
    add(container, list, tableView([label, "개수", "비율"], rows.map(function (r) {
      return [r.name, num(r.value), pct(r.value, total)];
    })));
  }
  function renderStateChart(ts) {
    var c = countBy(ts, function (t) { return t.state; });
    barChart(document.getElementById("state-chart"),
      D.states.map(function (s) { return { name: STATE_KO[s] || s, value: c[s] || 0 }; }), ts.length, "상태");
  }
  function renderAssigneeChart(ts) {
    var by = dict();
    ts.forEach(function (t) {
      var k = t.assignee === null ? NONE : t.assignee;
      var b = by[k] || (by[k] = { name: assigneeLabel(t.assignee), value: 0, states: dict() });
      b.value++; b.states[t.state] = (b.states[t.state] || 0) + 1;
    });
    var rows = Object.keys(by).map(function (k) {
      var b = by[k];
      b.extra = D.states.filter(function (s) { return b.states[s]; })
        .map(function (s) { return (STATE_KO[s] || s) + " " + b.states[s]; });
      return b;
    }).sort(function (a, b) { return b.value - a.value || (a.name < b.name ? -1 : 1); });
    barChart(document.getElementById("assignee-chart"), rows, ts.length, "담당");
  }
  function renderKpis(ts) {
    var k = clear(document.getElementById("kpis")), c = countBy(ts, function (t) { return t.state; });
    var verified = c.VERIFIED || 0;
    var hero = el("div", "card hero");
    var v = el("div", "value", num(verified));
    add(v, el("span", "of", " / " + num(ts.length)));
    var m = el("div", "meter"), fill = el("span");
    fill.style.width = (ts.length ? verified / ts.length * 100 : 0) + "%";
    m.setAttribute("role", "img");
    m.setAttribute("aria-label", "검증 완료 " + verified + " / " + ts.length);
    add(m, fill);
    add(k, add(hero, el("div", "label", "검증 완료된 할 일"), v, m));
    var ev = ts.reduce(function (s, t) { return s + t.evidence; }, 0);
    [["미확인", c.UNKNOWN || 0], ["준비됨", c.PREPARED || 0], ["막힘", c.BLOCKED || 0],
     ["담당 없음", ts.filter(function (t) { return t.assignee === null; }).length], ["증거 기록", ev]]
      .forEach(function (p) { add(k, add(el("div", "card tile"), el("div", "label", p[0]), el("div", "value", num(p[1])))); });
  }
  function renderGroups(ts) {
    var box = clear(document.getElementById("groups"));
    var by = dict();
    ts.forEach(function (t) { if (t.group !== null) (by[t.group] = by[t.group] || []).push(t); });
    var names = Object.keys(by).sort();
    if (!names.length) { add(box, el("p", "empty", "조건에 맞는 묶음이 없습니다.")); return; }
    var grid = el("div", "groups");
    names.forEach(function (g) {
      var list = by[g], done = list.filter(function (t) { return t.state === "VERIFIED"; }).length;
      var who = countBy(list, function (t) { return assigneeLabel(t.assignee); });
      var card = el("div", "group");
      var m = el("div", "meter"), f = el("span");
      f.style.width = (done / list.length * 100) + "%";
      add(m, f);
      m.setAttribute("role", "img");
      m.setAttribute("aria-label", g + " 검증 완료 " + done + " / " + list.length);
      add(card, el("div", "gname", g), el("div", "k", "lane " + list.length + "개 · 검증 완료 " + done + " / " + list.length), m,
          el("div", "k", Object.keys(who).sort().map(function (w) { return w + " " + who[w]; }).join(" · ")));
      hoverable(card, function () {
        var st = countBy(list, function (t) { return t.state; });
        return [done + " / " + list.length + " 검증 완료", "묶음 " + g].concat(D.states.filter(function (s) { return st[s]; })
          .map(function (s) { return (STATE_KO[s] || s) + " " + st[s]; }));
      });
      add(grid, card);
    });
    add(box, grid);
  }
  function bin(n) { for (var i = 0; i < BINS.length; i++) if (n >= BINS[i][0] && n <= BINS[i][1]) return i + 1; return 0; }
  function renderUnits(ts) {
    var box = clear(document.getElementById("units"));
    var by = dict();
    ts.forEach(function (t) { var u = by[t.unit] || (by[t.unit] = dict()); u[t.state] = (u[t.state] || 0) + 1; });
    var ids = D.units.map(function (u) { return u.id; }).filter(function (id) { return by[id]; });
    if (!ids.length) { add(box, el("p", "empty", "조건에 맞는 할 일이 없습니다.")); return; }
    var t = el("table", "heat"), th = el("thead"), hr = el("tr"), tb = el("tbody");
    add(hr, el("th", null, "사업"), el("th", null, "이름"), el("th", "n", "합계"));
    D.states.forEach(function (s) { var h = el("th", "state", STATE_SHORT[s] || s); h.title = STATE_KO[s] || s; add(hr, h); });
    ids.forEach(function (id) {
      var u = unitById[id] || { id: id, name: id }, row = el("tr"), counts = by[id], total = 0;
      D.states.forEach(function (s) { total += counts[s] || 0; });
      var nameCell = el("td", null, u.name);
      if (u.scope) add(nameCell, el("div", "key", u.scope));
      add(row, el("td", null, u.id), nameCell, el("td", "n", num(total)));
      D.states.forEach(function (s) {
        var n = counts[s] || 0, cell = el("td", "cell");
        if (n) {
          var hc = el("span", "hc b" + bin(n), num(n));
          hc.setAttribute("aria-label", u.id + " " + (STATE_KO[s] || s) + " " + n + "개");
          hoverable(hc, function () { return [num(n) + "개", u.id + " · " + (STATE_KO[s] || s)]; });
          add(cell, hc);
        } else add(cell, el("span", "sr", "0"));
        add(row, cell);
      });
      add(tb, row);
    });
    add(box, add(t, add(th, hr), tb));
    var sc = clear(document.getElementById("scale"));
    add(sc, el("span", null, "개수:"));
    BINS.forEach(function (b, i) {
      var s = el("span"), sw = el("span", "sw");
      sw.style.background = "var(--h" + (i + 1) + ")";
      add(sc, add(s, sw, el("span", null, b[2])));
    });
  }

  // ---------- growth ledger ----------
  function fmtVal(v, measure) {
    if (v === null || v === undefined) return "미확인";
    return Number(v).toLocaleString("ko-KR", { maximumFractionDigits: 2 }) + (measure || "");
  }
  function period(o) { return o.period_start === o.period_end ? o.period_end : o.period_start + "~" + o.period_end; }
  function obsCell(o, measure, empty) {
    var td = el("td");
    if (!o) { add(td, el("span", "k", empty)); return td; }
    var v = el("span", "val", fmtVal(o.value, measure));
    add(td, v, el("span", "basis", BASIS_KO[o.basis] || o.basis), el("div", "k", period(o)));
    return td;
  }
  function spark(trend, measure) {
    var NS = "http://www.w3.org/2000/svg", w = 88, h = 24, pad = 4;
    var svg = document.createElementNS(NS, "svg");
    svg.setAttribute("width", w); svg.setAttribute("height", h); svg.setAttribute("viewBox", "0 0 " + w + " " + h);
    svg.setAttribute("class", "spark"); svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", "추이: " + trend.map(function (t) { return t.period_end + " " + fmtVal(t.value, measure); }).join(", "));
    var vals = trend.map(function (t) { return t.value; });
    var mn = Math.min.apply(null, vals), mx = Math.max.apply(null, vals), span = (mx - mn) || 1;
    var pts = vals.map(function (v, i) {
      var x = pad + (vals.length === 1 ? 0 : i * (w - 2 * pad) / (vals.length - 1));
      var y = h - pad - (v - mn) / span * (h - 2 * pad);
      return [x, y];
    });
    var pl = document.createElementNS(NS, "polyline");
    pl.setAttribute("points", pts.map(function (p) { return p[0].toFixed(1) + "," + p[1].toFixed(1); }).join(" "));
    var c = document.createElementNS(NS, "circle"), last = pts[pts.length - 1];
    c.setAttribute("cx", last[0].toFixed(1)); c.setAttribute("cy", last[1].toFixed(1)); c.setAttribute("r", "3");
    svg.appendChild(pl); svg.appendChild(c);
    return svg;
  }
  function renderLedger() {
    var box = clear(document.getElementById("ledger")), all = D.ledger || [];
    var order = dict(); D.units.forEach(function (u, i) { order[u.id] = i; });
    var rows = all.filter(function (m) {
      if (F.unit && m.unit_id !== F.unit) return false;
      if (F.q && (m.name + " " + m.key + " " + (m.note || "")).toLowerCase().indexOf(F.q) < 0) return false;
      return true;
    }).sort(function (a, b) { return (order[a.unit_id] - order[b.unit_id]) || (a.id - b.id); });
    var withResult = rows.filter(function (m) { return m.latest; }).length;
    var weakOnly = rows.filter(function (m) { return !m.latest && (m.latest_reported || m.latest_estimate); }).length;
    document.getElementById("ledger-line").textContent = "지표 " + num(rows.length) + "개 · 결과(실측·정산) 있음 " +
      num(withResult) + "개 · 보고·예상만 있음 " + num(weakOnly) + "개 · 기록 없음 " + num(rows.length - withResult - weakOnly) + "개";
    var withMetrics = dict(); all.forEach(function (m) { withMetrics[m.unit_id] = 1; });
    var missing = D.units.filter(function (u) { return !withMetrics[u.id] && (!F.unit || F.unit === u.id); })
      .map(function (u) { return u.id; });
    document.getElementById("ledger-missing").textContent = missing.length ? "지표가 아직 정해지지 않은 사업: " + missing.join(", ") : "";
    if (!rows.length) { add(box, el("p", "empty", all.length ? "조건에 맞는 지표가 없습니다." : "아직 정의된 지표가 없습니다.")); return; }
    var t = el("table"), th = el("thead"), hr = el("tr"), tb = el("tbody");
    ["사업", "지표", "최신 결과", "직전 대비", "추이", "보고(증거 없음)", "예상", "기록"].forEach(function (h, i) {
      add(hr, el("th", i === 7 ? "n" : null, h));
    });
    rows.forEach(function (m) {
      var name = el("td");
      add(name, el("div", null, m.name), el("div", "key", m.key + " · " + m.measure + " · " +
        (m.aggregation === "flow" ? "기간 합계" : "시점 값") + " · " + (m.direction === "up" ? "높을수록 좋음" : "낮을수록 좋음")));
      if (m.note) add(name, el("div", "reason", m.note));
      var delta = el("td");
      if (m.change === null || m.change === undefined) add(delta, el("span", "k", m.latest ? "비교할 이전 결과 없음" : "—"));
      else {
        var sign = m.change > 0 ? "+" : m.change < 0 ? "−" : "±";
        var word = m.better === null ? "변화 없음" : m.better ? "▲ 개선" : "▼ 악화";
        add(delta, el("span", "val", sign + fmtVal(Math.abs(m.change), m.measure)),
            el("div", m.better === null ? "k" : m.better ? "better" : "worse", word));
      }
      var tr = el("td");
      if (m.trend && m.trend.length > 1) add(tr, spark(m.trend, m.measure)); else add(tr, el("span", "k", "—"));
      add(tb, add(el("tr"), el("td", null, m.unit_id), name, obsCell(m.latest, m.measure, "결과 없음"), delta, tr,
                  obsCell(m.latest_reported, m.measure, "—"), obsCell(m.latest_estimate, m.measure, "—"),
                  el("td", "n", num(m.observations))));
    });
    add(box, add(t, add(th, hr), tb));
  }

  // ---------- task table ----------
  var SORT = { key: "id", dir: 1 };
  var COLS = [
    ["id", "#", "n"], ["state", "상태"], ["title", "할 일"], ["unit", "사업"], ["group", "묶음"],
    ["assignee", "담당"], ["evidence", "증거", "n"], ["gates_ok", "릴리스 조건", "n"], ["updated_at", "마지막 변경"]
  ];
  function sortValue(t, k) {
    if (k === "state") return D.states.indexOf(t.state);
    var v = t[k];
    return v === null || v === undefined ? "\uffff" : v;
  }
  function renderTasks(ts) {
    var box = clear(document.getElementById("tasks"));
    if (!ts.length) { add(box, el("p", "empty", "조건에 맞는 할 일이 없습니다.")); return; }
    var rows = ts.slice().sort(function (a, b) {
      var x = sortValue(a, SORT.key), y = sortValue(b, SORT.key);
      return (x < y ? -1 : x > y ? 1 : a.id - b.id) * SORT.dir;
    });
    var t = el("table"), th = el("thead"), hr = el("tr"), tb = el("tbody");
    COLS.forEach(function (c) {
      var h = el("th", c[2] || null), b = el("button", "sortbtn", c[1]);
      b.type = "button";
      if (SORT.key === c[0]) {
        h.setAttribute("aria-sort", SORT.dir > 0 ? "ascending" : "descending");
        b.textContent = c[1] + (SORT.dir > 0 ? " ▲" : " ▼");
      }
      b.addEventListener("click", function () {
        SORT = { key: c[0], dir: SORT.key === c[0] ? -SORT.dir : 1 };
        renderTasks(current());
      });
      add(hr, add(h, b));
    });
    rows.forEach(function (x) {
      var titleCell = el("td");
      add(titleCell, el("div", null, x.title), el("div", "key", x.key));
      if (x.reason) add(titleCell, el("div", "reason", reasonKo(x.reason)));
      var st = el("td"); add(st, stateChip(x.state));
      add(tb, add(el("tr"), el("td", "n", x.id), st, titleCell, el("td", null, x.unit), el("td", null, x.group || "—"),
                  el("td", null, assigneeLabel(x.assignee)), el("td", "n", num(x.evidence)), el("td", "n", x.gates_ok + "/7"),
                  el("td", null, fmtTime(x.updated_at))));
    });
    add(box, add(t, add(th, hr), tb));
  }

  function current() { return D.tasks.filter(match); }
  function render() {
    var ts = current();
    document.getElementById("count-line").textContent =
      "할 일 " + num(D.tasks.length) + "개 중 " + num(ts.length) + "개 표시 (사업 " + num(D.units.length) + "개)";
    hideTip();
    renderKpis(ts); renderStateChart(ts); renderAssigneeChart(ts); renderGroups(ts); renderUnits(ts); renderLedger(); renderTasks(ts);
  }

  // ---------- theme ----------
  var THEMES = [["", "자동"], ["light", "밝게"], ["dark", "어둡게"]], ti = 0;
  document.getElementById("theme").addEventListener("click", function () {
    ti = (ti + 1) % THEMES.length;
    if (THEMES[ti][0]) document.documentElement.setAttribute("data-theme", THEMES[ti][0]);
    else document.documentElement.removeAttribute("data-theme");
    this.textContent = "화면: " + THEMES[ti][1];
  });
  window.addEventListener("scroll", hideTip, { passive: true });

  renderSystem();
  setupFilters();
  render();
})();
</script>
</body>
</html>
"""
