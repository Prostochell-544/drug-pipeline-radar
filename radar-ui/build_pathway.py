"""Собирает ``radar-ui/pathway_interactive.html`` из эталонной схемы маршрута РПЖ.

Исходный ``data/reference/Prostate_Cancer_Pathway.html`` не изменяется: в копию
добавляются стили кликабельных узлов, боковая панель и скрипт, который по клику
запрашивает у ``radar-ui/app.py`` данные узла (``/api/node/<id>``).

Запуск: ``python radar-ui/build_pathway.py``
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "data" / "reference" / "Prostate_Cancer_Pathway.html"
OUT = Path(__file__).resolve().parent / "pathway_interactive.html"

CSS = """
<style id="radar-interactive">
svg g[id]{cursor:pointer}
svg g[id]:hover rect{stroke:#a9d1ff;stroke-opacity:1;stroke-width:3}
svg g[id].radar-selected rect{stroke:#ffe0a2;stroke-opacity:1;stroke-width:4}
#radar-panel{position:fixed;top:0;right:0;width:min(440px,100vw);height:100vh;overflow:auto;background:#101f2b;
  border-left:1px solid #3f5a70;padding:18px 20px;transform:translateX(100%);transition:transform .2s;z-index:10;font-size:13px}
#radar-panel.open{transform:none}
#radar-panel h2{font-size:18px;margin:0 32px 4px 0}
#radar-panel .sub{color:#93b1c6;margin:0 0 12px}
#radar-panel .trial{border-top:1px solid #2a4358;padding:8px 0}
#radar-panel .trial b{color:#edf4fa}
#radar-panel .meta{color:#93b1c6}
#radar-panel .warn{color:#ffe0a2}
#radar-close{position:absolute;top:12px;right:14px}
</style>
"""

PANEL = """
<aside id="radar-panel" aria-live="polite"><button id="radar-close" type="button">✕</button><div id="radar-body"></div></aside>
"""

SCRIPT = r"""
<script id="radar-interactive-js">
(function(){
  const panel=document.getElementById('radar-panel'), body=document.getElementById('radar-body');
  document.getElementById('radar-close').onclick=()=>panel.classList.remove('open');
  function el(tag, cls, text){const e=document.createElement(tag); if(cls) e.className=cls; if(text!=null) e.textContent=text; return e;}
  function render(d){
    body.replaceChildren();
    body.append(el('h2',null,d.node.label));
    if(d.node.sublabel) body.append(el('p','sub',d.node.sublabel));
    body.append(el('p','meta','Узел: '+d.node.node_id+(d.node.disease_state?' · состояние '+d.node.disease_state:'')));
    body.append(el('p','warn','Медианы OS/PFS из разных КИ не ранжируются напрямую: популяции, линии и конечные точки различаются.'));
    const radar=d.radar_trials||[];
    if(radar.length){
      body.append(el('p',null,'Найдено радаром (CT.gov), сопоставление с узлом: '+radar.length));
      for(const t of radar.slice(0,15)){
        const box=el('div','trial');
        const a=el('a',null,t.registry_id); a.href=t.source_url; a.target='_blank'; a.rel='noopener';
        box.append(a);
        box.append(el('span',null,' · '+(t.inn||'молекула не определена')+' · '+t.phase+' · '+(t.overall_status||'')));
        box.append(el('div','meta',(t.cohort_status==='CONFIRMED'?'подтверждено':'гипотеза')+': '+t.cohort_rule));
        body.append(box);
      }
    }
    if(!d.trials.length){ body.append(el('p','meta','К узлу не привязаны исследования эталона.')); return; }
    body.append(el('p',null,'Исследования эталона: '+d.trials.length));
    for(const t of d.trials){
      const box=el('div','trial');
      box.append(el('b',null,t.id+' · '+t.acronym+' ('+t.phase+')'));
      box.append(el('div',null,t.experimental_arm+'  vs  '+t.control_arm));
      for(const e of t.endpoints){
        const parts=[e.endpoint_code+(e.progression_kind?' ['+e.progression_kind+']':''), e.status];
        if(e.value!=null) parts.push('HR '+e.value+(e.ci_low!=null?' ('+e.ci_low+'–'+e.ci_high+')':''));
        box.append(el('div','meta',parts.join(' · ')));
      }
      const a=el('a',null,'первичный источник'); a.href=t.source_url; a.target='_blank'; a.rel='noopener';
      box.append(a); body.append(box);
    }
  }
  document.querySelectorAll('svg g[id]').forEach(g=>{
    g.addEventListener('click',async()=>{
      document.querySelectorAll('svg g.radar-selected').forEach(x=>x.classList.remove('radar-selected'));
      g.classList.add('radar-selected'); panel.classList.add('open');
      body.replaceChildren(el('p','meta','Загрузка…'));
      try{
        const r=await fetch('/api/node/'+encodeURIComponent(g.id));
        if(!r.ok) throw new Error(r.status);
        render(await r.json());
      }catch(err){
        body.replaceChildren(el('p','warn','Данные узла доступны при запуске: python radar-ui/app.py'));
      }
    });
  });
})();
</script>
"""


def build() -> Path:
    html = SRC.read_text(encoding="utf-8")
    for marker in ("</head>", "</body>"):
        if marker not in html:
            raise SystemExit(f"в {SRC.name} не найден {marker}")
    html = html.replace("</head>", CSS + "</head>", 1)
    html = html.replace("</body>", PANEL + SCRIPT + "</body>", 1)
    OUT.write_text(html, encoding="utf-8")
    return OUT


if __name__ == "__main__":
    print(f"собрано: {build()}")
    sys.exit(0)
