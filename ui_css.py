#!/usr/bin/env python3
"""Shared Hippocampus typography and chrome CSS.

Imported by the front door and by sibling screens (Local LLM servers)
so type size, family, headings, and buttons stay in sync.
"""

CSS = """
:root{--bg:#f5f7f9;--surface:#fff;--ink:#18222e;--muted:#5b6675;--line:#e3e7ec;
--teal:#0f6f68;--teal2:#0b524c;--amber:#a85a06;--amberbg:#fdf2e2;--amberln:#eecb94;
--ok:#2c7a4d;--okbg:#eaf6ee;--danger:#b23b3b;--mono:ui-monospace,Menlo,Consolas,monospace;}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:880px;margin:0 auto;padding:28px 20px 80px}
.top{display:flex;justify-content:space-between;align-items:baseline}
h1{font-size:23px;margin:0;letter-spacing:-.01em}
.sub{color:var(--muted);margin:2px 0 22px;font-size:14px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:12px;
padding:20px 22px 22px;margin:16px 0;box-shadow:0 1px 2px rgba(20,30,45,.04)}
.card h2{font-size:12px;text-transform:uppercase;letter-spacing:.07em;color:var(--muted);
margin:0 0 14px;font-weight:700}
label{display:block;font-size:13px;color:var(--muted);margin:0 0 5px}
input[type=text],input[type=file],input[type=search],input[type=number],textarea{width:100%;padding:10px 12px;
border:1px solid var(--line);border-radius:8px;font:15px/1.4 inherit;background:#fff;color:var(--ink)}
input[type=number].choice{width:4.5em;text-align:center}
input.data{font-family:var(--mono)}:focus-visible{outline:2px solid var(--teal);outline-offset:1px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
button,a.btn{appearance:none;border:none;border-radius:9px;padding:11px 17px;font:600 15px inherit;
cursor:pointer;text-decoration:none;display:inline-block}
.primary{background:var(--teal);color:#fff}.primary:hover{background:var(--teal2)}
.ghost{background:#fff;color:var(--ink);border:1px solid var(--line)}.ghost:hover{border-color:var(--muted)}
.commit{background:var(--ok);color:#fff}.exit{background:#fff;color:var(--danger);border:1px solid var(--line);
padding:7px 13px;font-size:14px}.exit:hover{border-color:var(--danger)}
.hint{font-size:13px;color:var(--muted);margin:8px 0 0}
.badge{display:inline-block;font-size:11px;font-weight:700;letter-spacing:.03em;padding:2px 9px;
border-radius:99px;margin-left:8px}
.badge.lab{background:#eef2f7;color:#3a5673}.badge.conv{background:var(--amberbg);color:var(--amber)}
.item{border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin:10px 0}
.item.need{border-color:var(--amberln);background:var(--amberbg)}
.status{font-size:13px;font-weight:600}.status.ok{color:var(--ok)}.status.need{color:var(--amber)}
.fname{font-family:var(--mono);font-size:13px}
.banner{border-radius:10px;padding:12px 15px;margin:0 0 16px;font-size:14px}
.banner.ok{background:var(--okbg);border:1px solid #bfe2cd;color:var(--ok)}
.banner.warn{background:var(--amberbg);border:1px solid var(--amberln);color:var(--amber)}
.banner.note{background:#eef3f8;border:1px solid #d3e0ec;color:#3a5673}
pre{background:#0f1722;color:#d7e2ef;border-radius:10px;padding:15px;overflow:auto;
font:13px/1.5 var(--mono);margin:8px 0 0;white-space:pre-wrap}
.grid3{display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px}.mono{font-family:var(--mono)}
.small{font-size:13px;color:var(--muted)}
.patient-form{display:flex;flex-direction:column;gap:14px;margin:18px 0 0;padding:16px 0 4px;
border-top:1px solid var(--line)}
.patient-field{display:flex;flex-direction:column;flex:1;min-width:0}
.patient-field .under{margin:5px 0 0;font-size:12px;color:var(--muted);font-weight:600;
letter-spacing:.04em}
.patient-field .robox{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:8px;
background:#f5f7f9;color:var(--ink);font:15px/1.4 inherit;min-height:42px;box-sizing:border-box}
.patient-field-row{display:flex;gap:12px;align-items:flex-start;flex-wrap:wrap}
.patient-field-row .patient-actions{align-self:flex-start}
.btn-stack{display:flex;flex-direction:column;gap:8px;align-items:flex-start}
"""

# Doubled Hippocampus typography. Put class="large-type" on <body>.
# Used by Local LLM servers (/llm/) and Lab Records Database (/labs/).
LARGE_TYPE_CSS = """
body.large-type { font:32px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
                overflow-x:hidden; }
body.large-type .wrap { max-width:880px; width:100%; box-sizing:border-box; overflow-wrap:anywhere; }
body.large-type h1 { font-size:46px; }
body.large-type .sub { font-size:28px; }
body.large-type .card { padding:40px 24px 44px; }
body.large-type .card h2 { font-size:24px; }
body.large-type label { font-size:26px; }
body.large-type .small, body.large-type .hint { font-size:26px; }
body.large-type .banner { font-size:28px; padding:24px 30px; }
body.large-type .banner.err { background:var(--amberbg); border:1px solid var(--amberln);
                            color:var(--danger); }
body.large-type .nav { display:flex; gap:14px; align-items:center; margin-bottom:18px;
                     flex-wrap:wrap; }
body.large-type .nav a { text-decoration:none; color:var(--muted); font-weight:600;
                       padding:12px 20px; border-radius:14px; font-size:32px; }
body.large-type .nav .sp { flex:1; }
body.large-type button, body.large-type a.btn, body.large-type .btn {
  font-size:30px; font-weight:600; padding:22px 34px; border-radius:18px; }
body.large-type .btn.sm, body.large-type .exit { font-size:28px; padding:14px 26px; }
body.large-type .btn.danger { color:var(--danger); border:1px solid var(--line); background:#fff; }
body.large-type .btn[disabled], body.large-type .btn:disabled { opacity:.45; cursor:not-allowed; }
body.large-type .btns { display:flex; gap:16px; flex-wrap:wrap; margin-top:16px; }
body.large-type input[type=text],
body.large-type input[type=number],
body.large-type input[type=search],
body.large-type textarea,
body.large-type select { padding:20px 24px; border:1px solid var(--line); border-radius:16px;
                       font:30px/1.4 inherit; background:#fff; color:var(--ink);
                       max-width:100%; box-sizing:border-box; }
body.large-type .mono { font-size:26px; overflow-wrap:anywhere; word-break:break-word; }
body.large-type .ro, body.large-type .pos { font-size:26px; }
body.large-type .chip { display:inline-block; font-size:22px; font-weight:700; padding:4px 16px;
                      border-radius:99px; background:var(--chipbg,#eef2f7); color:#3a5673; }
body.large-type .chip.on { background:var(--okbg); color:var(--ok); }
body.large-type .chip.off { background:#eef2f7; color:var(--muted); }
body.large-type .chip.warn { background:var(--amberbg); color:var(--amber); }
body.large-type .kv { display:grid; grid-template-columns:minmax(0,1.1fr) minmax(0,2fr);
                    gap:8px 16px; }
body.large-type .kv div:nth-child(odd) { color:var(--muted); font-size:26px;
                                       text-transform:uppercase; letter-spacing:.04em;
                                       padding-top:4px; }
body.large-type .bar { height:16px; background:#e3e7ec; border-radius:99px; overflow:hidden;
                     margin-top:12px; }
body.large-type .bar i { display:block; height:100%; background:var(--teal); }
body.large-type th { font-size:22px; padding:8px 12px; }
body.large-type td { padding:8px 8px; font-size:26px; }
body.large-type td input { padding:10px 14px; font-size:26px; }
body.large-type .table-scroll { overflow-x:auto; max-width:100%; -webkit-overflow-scrolling:touch; }
body.large-type .searchbar .btn.spy { font-size:36px; padding:14px 24px; }
@media (max-width:600px) {
  body.large-type .kv { grid-template-columns:1fr; }
  body.large-type .wrap { padding-left:16px; padding-right:16px; }
  body.large-type .grid { grid-template-columns:1fr; }
}
"""

# 75% of large-type. Put class="medium-type" on <body>.
# Used by Lab Records Database (/labs/).
MEDIUM_TYPE_CSS = """
body.medium-type { font:24px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
                overflow-x:hidden; }
body.medium-type .wrap { max-width:880px; width:100%; box-sizing:border-box; overflow-wrap:anywhere; }
body.medium-type h1 { font-size:35px; }
body.medium-type .sub { font-size:21px; }
body.medium-type .card { padding:30px 18px 33px; }
body.medium-type .card h2 { font-size:18px; }
body.medium-type label { font-size:20px; }
body.medium-type .small, body.medium-type .hint { font-size:20px; }
body.medium-type .banner { font-size:21px; padding:18px 23px; }
body.medium-type .banner.err { background:var(--amberbg); border:1px solid var(--amberln);
                            color:var(--danger); }
body.medium-type .nav { display:flex; gap:11px; align-items:center; margin-bottom:14px;
                     flex-wrap:wrap; }
body.medium-type .nav a { text-decoration:none; color:var(--muted); font-weight:600;
                       padding:9px 15px; border-radius:11px; font-size:24px; }
body.medium-type .nav .sp { flex:1; }
body.medium-type button, body.medium-type a.btn, body.medium-type .btn {
  font-size:23px; font-weight:600; padding:17px 26px; border-radius:14px; }
body.medium-type .btn.sm, body.medium-type .exit { font-size:21px; padding:11px 20px; }
body.medium-type .btn.danger { color:var(--danger); border:1px solid var(--line); background:#fff; }
body.medium-type .btn[disabled], body.medium-type .btn:disabled { opacity:.45; cursor:not-allowed; }
body.medium-type .btns { display:flex; gap:12px; flex-wrap:wrap; margin-top:12px; }
body.medium-type input[type=text],
body.medium-type input[type=number],
body.medium-type input[type=search],
body.medium-type textarea,
body.medium-type select { padding:15px 18px; border:1px solid var(--line); border-radius:12px;
                       font:23px/1.4 inherit; background:#fff; color:var(--ink);
                       max-width:100%; box-sizing:border-box; }
body.medium-type .mono { font-size:20px; overflow-wrap:anywhere; word-break:break-word; }
body.medium-type .ro, body.medium-type .pos { font-size:20px; }
body.medium-type .chip { display:inline-block; font-size:17px; font-weight:700; padding:3px 12px;
                      border-radius:99px; background:var(--chipbg,#eef2f7); color:#3a5673; }
body.medium-type .chip.on { background:var(--okbg); color:var(--ok); }
body.medium-type .chip.off { background:#eef2f7; color:var(--muted); }
body.medium-type .chip.warn { background:var(--amberbg); color:var(--amber); }
body.medium-type .kv { display:grid; grid-template-columns:minmax(0,1.1fr) minmax(0,2fr);
                    gap:6px 12px; }
body.medium-type .kv div:nth-child(odd) { color:var(--muted); font-size:20px;
                                       text-transform:uppercase; letter-spacing:.04em;
                                       padding-top:3px; }
body.medium-type .bar { height:12px; background:#e3e7ec; border-radius:99px; overflow:hidden;
                     margin-top:9px; }
body.medium-type .bar i { display:block; height:100%; background:var(--teal); }
body.medium-type th { font-size:17px; padding:6px 9px; }
body.medium-type td { padding:6px 6px; font-size:20px; }
body.medium-type td input { padding:8px 11px; font-size:20px; }
body.medium-type .table-scroll { overflow-x:auto; max-width:100%; -webkit-overflow-scrolling:touch; }
body.medium-type .searchbar .btn.spy { font-size:27px; padding:11px 18px; }
@media (max-width:600px) {
  body.medium-type .kv { grid-template-columns:1fr; }
  body.medium-type .wrap { padding-left:16px; padding-right:16px; }
  body.medium-type .grid { grid-template-columns:1fr; }
}
"""
