"""Read-only offline review of track decisions and provisional visual comparisons."""

from html import escape
import json
import re


_FIELDS = (
    "id", "camera", "frames", "crossed", "crossings", "itc_auto", "prediction",
    "candidate", "body", "reason", "manual_review", "flags", "visual", "notes",
    "cohort", "valid_reference", "axle_count", "commercial_choice", "construction",
    "axle_hint", "gross_kg", "weight_evidence", "usable_views", "class_review",
    "tracking_review", "reviewed_output", "reference_switch", "model_review", "audit_hold",
)
_VIEW = ("path", "frame", "elapsed_us", "width_px", "height_px")


def _track(row):
    # Exclude full model outputs, file metadata and any other unneeded input.
    track = {key: row.get(key) for key in _FIELDS}
    track["views"] = []
    for view in row["views"]:
        if not re.fullmatch(r"crops/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+\.jpg", view["path"]):
            raise ValueError("Expected a relative JPEG in the video crop folder")
        track["views"].append({key: view[key] for key in _VIEW})
    return track


def _percent(value):
    return "—" if value is None else f"{value:.1%}"


def _sample(summary):
    classes = summary["per_class"]
    count = sum(item["reference"] for item in classes)
    if not count:
        return '<p class="note">No eligible reference labels. Agreement cannot be measured.</p>'
    scope = f"{count:,} scored tracks"
    if "sampled" in summary:
        scope += f' from {summary["sampled"]:,} blind reviews'
    missing = [escape(item["code"]) for item in classes if not item["reference"]]
    caveat = f' No eligible samples for {", ".join(missing)}.' if missing else ""
    body = []
    for item in classes:
        n = item["reference"]
        if not n and not item["called"]:
            continue
        coverage = (n - item["unassigned"]) / n if n else None
        body.append(
            f'<tr><th scope="row">{escape(item["code"])}</th>'
            f'<td>{n:,}</td><td>{item["correct"]:,}</td><td>{item["wrong"]:,}</td>'
            f'<td>{item["unassigned"]:,}</td><td>{_percent(coverage)}</td>'
            f'<td><b>{_percent(item["recall"])}</b></td>'
            f'<td>{item["called"]:,}</td><td>{_percent(item["precision"])}</td></tr>'
        )
    return f"""
<p class="note"><strong>{scope}</strong> across all videos. The sample may overrepresent
some vehicle types.{caveat}</p>
<div class="table" tabindex="0" role="region" aria-label="Agreement by reference class">
<table><thead><tr><th>Class</th><th>Sample</th><th>Matches</th><th>Different</th>
<th>Unassigned</th><th>Coverage</th><th>Agreement</th><th>Predicted</th><th>Precision</th>
</tr></thead><tbody>{''.join(body)}</tbody></table></div>
<p class="key">Coverage measures how often the model predicted a class, including predictions
held for review. Agreement counts matches across the whole sample for each class, including
unassigned tracks. Precision counts matches among predictions for that class. A dash means
the denominator is zero.</p>"""


def render(rows, summary) -> str:
    """Return a portable page to save next to the crops directory."""
    tracks = [_track(row) for row in rows]
    counts = summary.get("counts", {})
    split = "All review reasons"
    if "model_review" in counts and "extra_audit" in counts:
        split = f'{counts["model_review"]:,} model + {counts["extra_audit"]:,} blind audit'
    # HTML parsers recognize a closing script tag even within a JSON string.
    data = json.dumps(tracks, allow_nan=False, separators=(",", ":")).replace("<", r"\u003c")
    return (_HEAD
            + f"""<section aria-label="All videos" class="metrics">
<div>Tracks<b>{summary["tracks"]:,}</b>{summary["frames"]:,} video frames</div>
<div>Crossing tracks<b>{summary["crossing_tracks"]:,}</b>{summary["events"]:,} crossing events</div>
<div>Manual review<b id="manual"></b>{split}</div>
<div>Class review<b id="classes"></b><span id="unknown"></span> unassigned</div>
<div>Tracking concerns<b id="issues"></b>Check continuity</div>
</section>
<section class="sample"><h2>Agreement by class</h2>"""
            + _sample(summary) + _QUEUE + data + _SCRIPT)


_HEAD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy"
 content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' file:; base-uri 'none'; form-action 'none'">
<title>ITC vehicle classification · Track review</title>
<style>
*{box-sizing:border-box}
:root{--ink:#163337;--accent:#00685f;--muted:#50666b;--line:#d5e0df;--warm:#874300}
body{margin:0;background:#f4f7f7;color:var(--ink);font:15px/1.5 system-ui,sans-serif;font-variant-numeric:tabular-nums}
main{width:min(1180px,94%);margin:auto;padding:28px 0 44px}
h1,h2,h3,p{margin:0}h1{font-size:clamp(28px,3vw,38px);letter-spacing:-.035em}
h2{font-size:21px;letter-spacing:-.02em}h3{font:600 17px ui-monospace,monospace;overflow-wrap:anywhere}
.flex,nav{display:flex;gap:10px;align-items:center;justify-content:space-between;flex-wrap:wrap}
.eyebrow{color:var(--accent);font-weight:750;letter-spacing:.11em;font-size:12px;text-transform:uppercase}
.pill{display:inline-block;padding:4px 10px;border-radius:6px;background:#dff2eb;color:#07594c;font-weight:700;font-size:13px}
.warning{color:var(--warm);background:#ffedd1}
.note,.key,dt,label,nav,.meta,.metrics{color:var(--muted);font-size:14px}
.key,.meta{font-size:13px}.key{margin-top:10px}
.metrics,.sample,article,dialog{background:white;border:1px solid var(--line);border-radius:12px}
.metrics{display:grid;grid-template-columns:repeat(5,1fr);margin:20px 0;overflow:hidden}
.metrics div{padding:15px 20px;border-right:1px solid var(--line);font-size:13px}
.metrics div:last-child{border:none}.metrics b{display:block;font-size:27px;color:var(--ink)}
#manual,#classes{color:var(--warm)}
.sample,article{padding:18px 20px}.sample{margin-bottom:26px}.table{overflow:auto;margin-top:14px}
table{width:100%;font-size:14px;text-align:right;border-collapse:collapse}
th,td{padding:8px 10px;white-space:nowrap;border-bottom:1px solid #e3eaea}
th:first-child{text-align:left;position:sticky;left:0;background:white}
thead{font-size:13px}thead th{background:#edf4f3}thead th:first-child{background:#edf4f3}td b{color:var(--accent)}
button,input,select{font:inherit;font-size:14px;color:var(--ink);padding:9px 11px;background:white;
 border:1px solid #adbfbe;border-radius:7px;min-width:0}
button,select{cursor:pointer}button{font-weight:600;color:var(--accent)}
button:enabled:hover{border-color:var(--accent);background:#e5f4ef}
button:disabled{color:#647578;background:#edf2f2;cursor:default}
:focus-visible{outline:3px solid #0d80ca;outline-offset:2px}
#filters{display:grid;grid-template-columns:1.3fr 1fr 1fr 1fr 1.2fr auto;gap:10px;margin:14px 0;align-items:end}
label{font-size:13px;font-weight:600;min-width:0}
input,select{display:block;width:100%;margin-top:4px;font-weight:400;height:41px}
nav{margin:12px 0}nav div:not([hidden]){display:flex;gap:8px;align-items:center}nav button{padding:6px 11px}
#cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
article{min-width:0;overflow-wrap:anywhere}
.strip{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin:12px 0}
.strip button{aspect-ratio:1.5;border:none;background:#1e2d32;position:relative;overflow:hidden;
 padding:0;cursor:zoom-in;color:white;font-size:12px}
.strip img,dialog img{display:block;width:100%;height:100%;object-fit:contain}
.strip span{position:absolute;bottom:3px;right:4px;background:#13262ae6;padding:1px 5px;border-radius:4px}
dl{margin:0;display:grid;grid-template-columns:105px 1fr;gap:6px 10px;font-size:14px}
dd{margin:0;min-width:0}.issue{color:var(--warm);font-weight:600}
details{margin-top:10px;border-top:1px solid var(--line);padding-top:9px}
summary{cursor:pointer;color:var(--accent);font-weight:600;font-size:14px}details dl{margin-top:8px}
dialog{width:min(90vw,880px);padding:18px;color:var(--ink)}
dialog::backdrop{background:#0b2027d9}
#photo{height:55vh;display:grid;place-items:center;background:#17292d;color:white;margin:14px 0}
#photo img{max-height:55vh}
@media(max-width:900px){
 .metrics{grid-template-columns:repeat(3,1fr)}.metrics div{border:none;padding:12px}
 #filters{grid-template-columns:repeat(3,1fr)}#cards{grid-template-columns:1fr}
}
@media(max-width:570px){
 main{padding-top:16px}.metrics,#filters{grid-template-columns:repeat(2,1fr)}
 .metrics div:first-child{grid-column:1/-1;background:#edf4f3}
 article,.sample{padding:13px}dl{grid-template-columns:88px 1fr}nav div{width:100%;justify-content:space-between}
}
</style></head>
<body><main>
<header><div class="flex"><span class="eyebrow">ITC vehicle classification</span>
<span class="pill warning">Provisional AI review</span></div>
<h1>Track review</h1>
<p><strong>AI visual agreement only.</strong> No human ground truth or ITC approval is established.
Images cannot verify a van’s gross weight in the field.</p>
<p class="note">The same vehicle may appear in several tracks. A track can also switch between vehicles.</p></header>
<noscript>Enable JavaScript to see review counts, filters and local image crops.</noscript>"""


_QUEUE = """</section>
<section id="queue"><div class="flex"><h2>Review queue</h2><span class="meta">Offline · Read only</span></div>
<p class="note" id="audit"></p>
<p class="note">Class and tracking concerns can overlap. A pending check holds the output at UNKNOWN
even when the model predicts a class. Filters affect only this queue.</p>
<div id="filters">
<label>Review status<select id="status">
<option value="manual">Manual review</option><option value="all">All tracks</option>
<option value="model">Model flags</option><option value="audit">Added by blind audit</option>
<option value="classes">Class review</option><option value="issues">Tracking concerns</option>
<option value="unknown">Unassigned class</option>
<option value="scored">Scored sample</option><option value="different">Class disagreement</option>
<option value="switches">Suspected ID switch</option>
</select></label>
<label>Video<select id="video"><option value="">All videos</option></select></label>
<label>Predicted class<select id="prediction"><option value="">All classes</option></select></label>
<label>Counting line<select id="line"><option value="">All tracks</option>
<option value="yes">Crossed</option><option value="no">Did not cross</option></select></label>
<label>Track ID<input id="query" type="search" placeholder="Search by ID" autocomplete="off"></label>
<button id="clear">Show all</button></div>
<nav aria-label="Results"><span id="results" role="status"></span><div class="pages"></div></nav>
<div id="cards"></div>
<nav aria-label="More results"><span></span><div class="pages"></div></nav>
</section></main>
<dialog aria-labelledby="title"><div class="flex"><h3 id="title"></h3><button id="close">Close</button></div>
<div id="photo"></div><div class="flex"><button id="earlier">Earlier</button><span id="frame"></span>
<button id="later">Later</button></div></dialog>
<script type="application/json" id="data">"""


_SCRIPT = """</script>
<script>
'use strict';
const byId = id => document.getElementById(id);
const rows = JSON.parse(byId('data').textContent);
const format = n => n.toLocaleString('en-US');
const words = value => value.replaceAll('_', ' ');
function element(tag, text, css) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (css) node.className = css;
  return node;
}
function concerns(row) {
  const flags = new Set(row.flags);
  if (row.crossings > 1 || row.reason === 'repeat_crossing') flags.add('repeat_crossing');
  if (!flags.size && (row.tracking_review || row.reason === 'track_continuity')) flags.add('track_continuity');
  return [...flags].map(words);
}
const statusTests = {
  all: () => true,
  manual: r => r.manual_review,
  model: r => r.model_review ?? r.manual_review,
  audit: r => r.audit_hold,
  classes: r => r.class_review ?? (r.prediction === 'UNKNOWN'),
  unknown: r => r.prediction === 'UNKNOWN',
  issues: r => concerns(r).length > 0,
  scored: r => r.valid_reference,
  switches: r => r.reference_switch,
  different: r => r.valid_reference && r.prediction !== 'UNKNOWN' && r.prediction !== r.visual
};
for (const key of ['manual', 'classes', 'unknown', 'issues']) {
  byId(key).textContent = format(rows.filter(statusTests[key]).length);
}
const added = rows.filter(statusTests.audit).length;
if (added) {
  byId('audit').textContent = 'The model flagged ' + format(rows.filter(statusTests.model).length)
    + ' tracks. The blind audit added ' + format(added) + ' more after scoring.';
}
for (const [id, field] of [['video','camera'], ['prediction','prediction']]) {
  for (const value of [...new Set(rows.map(r => r[field]))].sort()) {
    byId(id).add(new Option(value, value));
  }
}
if (!rows.some(statusTests.manual)) byId('status').value = 'all';

const dialog = document.querySelector('dialog');
function showImage(target, view, lazy) {
  const image = element('img');
  image.alt = 'Frame ' + view.frame;
  if (lazy) image.loading = 'lazy';
  image.onerror = () => image.replaceWith('Crop unavailable');
  image.src = view.path;
  target.append(image);
}
function inspect(row, index) {
  const view = row.views[index];
  byId('title').textContent = row.id + ' · View ' + (index + 1) + ' of ' + row.views.length;
  byId('frame').textContent = 'Frame ' + view.frame + ' · ' + (view.elapsed_us / 1e6).toFixed(3)
    + ' s · ' + view.width_px + ' × ' + view.height_px + ' px';
  byId('photo').replaceChildren();
  showImage(byId('photo'), view, false);
  byId('earlier').disabled = index === 0;
  byId('later').disabled = index + 1 === row.views.length;
  byId('earlier').onclick = () => inspect(row, index - 1);
  byId('later').onclick = () => inspect(row, index + 1);
  if (!dialog.open) dialog.showModal();
}
byId('close').onclick = () => dialog.close();
dialog.onkeydown = event => {
  if (event.key === 'ArrowLeft') byId('earlier').click();
  if (event.key === 'ArrowRight') byId('later').click();
};

function entry(list, name, value, css) {
  list.append(element('dt', name), element('dd', value, css));
}
function card(row) {
  const article = element('article');
  const header = element('div', null, 'flex');
  header.append(element('h3', row.id), element('span', 'Prediction · ' + row.prediction,
    row.manual_review ? 'pill warning' : 'pill'));
  const info = [format(row.frames) + ' frames', row.crossings + (row.crossings === 1 ? ' crossing' : ' crossings')];
  if (row.manual_review) info.push(row.audit_hold ? 'Added by blind audit' : 'Manual review');
  const strip = element('div', null, 'strip');
  if (!row.views.length) strip.append(element('span','No crops','meta'));
  row.views.slice(0, 3).forEach((view, i) => {
    const button = element('button');
    button.setAttribute('aria-label', 'Inspect ' + row.id + ' frame ' + view.frame);
    showImage(button, view, true);
    if (i === 2 && row.views.length > 3) button.append(element('span', '+' + (row.views.length - 3) + ' more'));
    button.onclick = () => inspect(row, i);
    strip.append(button);
  });
  const list = element('dl');
  const output = row.reviewed_output ?? (row.manual_review ? 'UNKNOWN' : row.prediction);
  entry(list, 'Output', output + (row.manual_review ? ' · Held for review' : ''));
  entry(list, row.audit_hold ? 'Audit reason' : 'Class reason', words(row.reason),
    row.audit_hold || statusTests.classes(row) ? 'issue' : '');
  const flags = concerns(row);
  entry(list, 'Tracking', flags.join(', ') || 'No automatic flags', flags.length ? 'issue' : '');
  entry(list, 'Suggestion', row.candidate === 'UNKNOWN' ? 'None' : row.candidate);
  if (row.visual) {
    const scored = row.valid_reference ? 'scored' : 'excluded from scoring';
    entry(list, 'Blind label', [row.visual, row.cohort, scored].filter(Boolean).join(' · '));
  }
  if (row.notes) entry(list, 'Review notes', row.notes);
  const details = element('details');
  const evidence = element('dl');
  entry(evidence, 'Baseline', row.itc_auto);
  entry(evidence, 'Body type', row.body);
  if (row.usable_views != null) entry(evidence, 'Usable views', row.usable_views + ' of ' + row.views.length);
  if (row.commercial_choice) entry(evidence, 'Second model', row.commercial_choice);
  if (row.construction) entry(evidence, 'Construction', row.construction);
  if (row.axle_hint) entry(evidence, 'Axle hint', row.axle_hint);
  entry(evidence, 'Axle count', row.axle_count ?? 'Unconfirmed');
  if (row.gross_kg != null) entry(evidence, 'Gross weight', format(row.gross_kg) + ' kg');
  if (row.weight_evidence) entry(evidence, 'Evidence', row.weight_evidence);
  details.append(element('summary', 'Model evidence'), evidence);
  article.append(header, element('p', info.join(' · '), 'meta'), strip, list, details);
  return article;
}

const pageSize = 12;
function display(page = 0) {
  const test = statusTests[byId('status').value];
  const video = byId('video').value, prediction = byId('prediction').value;
  const line = byId('line').value, query = byId('query').value.trim().toLowerCase();
  const found = rows.filter(r => test(r) && (!video || r.camera === video)
    && (!prediction || r.prediction === prediction) && (!line || r.crossed === (line === 'yes'))
    && r.id.toLowerCase().includes(query));
  const start = page * pageSize, end = Math.min(start + pageSize, found.length);
  byId('cards').replaceChildren(...found.slice(start, end).map(card));
  byId('results').textContent = found.length ? format(start + 1) + '–' + format(end)
    + ' of ' + format(found.length) + ' tracks' : 'No matching tracks.';
  for (const bar of document.querySelectorAll('.pages')) {
    const prev = element('button', 'Previous'), next = element('button', 'Next');
    prev.disabled = page === 0;
    next.disabled = end === found.length;
    const turn = delta => {
      display(page + delta);
      byId('queue').scrollIntoView();
    };
    prev.onclick = () => turn(-1);
    next.onclick = () => turn(1);
    bar.replaceChildren(prev, element('span', (page + 1) + ' / ' + Math.ceil(found.length / pageSize)), next);
    bar.hidden = found.length <= pageSize;
  }
}
byId('filters').oninput = () => display();
byId('clear').onclick = () => {
  for (const field of document.querySelectorAll('#filters select, #filters input')) field.value = '';
  byId('status').value = 'all';
  display();
};
display();
</script></body></html>
"""
