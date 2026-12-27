"""The page that shows a proposal: the diagram, a switch between before and after, and a close look at each change with
the reason for it. One file without outside parts. It takes the colors of the app that shows it, or the system's."""
import base64
import html
from pathlib import Path
from typing import NamedTuple


MARK = "made by lv mock"                                      # in each file of a proposal: these may be replaced
HEAD = f'<!doctype html>\n<html lang="en"><meta charset="utf-8"><meta name="generator" content="{MARK}">'


class Change(NamedTuple):
    title: str
    why: str
    box: tuple[int, int, int, int]                            # its place in both pictures: top, left, bottom, right


class Stand(NamedTuple):
    """A subVI that is still to be written."""
    name: str
    icon: bytes                                               # a PNG
    borrowed: str | None                                      # the VI whose icon that is


STYLE = """
:root{color-scheme:light dark}
*{box-sizing:border-box}
body{font:14px/1.5 var(--font-sans,system-ui,sans-serif);max-width:1400px;margin-inline:auto}
h1{font-size:16px;font-weight:600;margin:0}
h2{font-size:14px;font-weight:600;margin:0;display:flex;gap:8px;align-items:center}
h2 b{flex:none;width:20px;height:20px;border-radius:50%;background:var(--foreground,CanvasText);color:var(--background,Canvas);font-size:12px;display:grid;place-items:center}
p{margin:0}
.quiet,figcaption{color:var(--muted-foreground,light-dark(#666,#a0a0a0))}
.bar{display:flex;justify-content:space-between;align-items:center;gap:8px 16px;flex-wrap:wrap;margin-bottom:10px}
.switch{display:inline-flex;background:var(--secondary,light-dark(#eee,#2a2a2a));border-radius:8px;padding:3px}
.switch button{all:unset;cursor:pointer;padding:4px 16px;border-radius:6px;font-weight:500}
.switch button[aria-pressed=true]{background:var(--background,Canvas);box-shadow:0 1px 2px #0004}
.switch button:focus-visible{outline:2px solid var(--ring,Highlight)}
.scroll,.shot{border:1px solid var(--border,light-dark(#ddd,#333));border-radius:var(--radius,8px);background-color:#fff}
.scroll{overflow-x:auto;cursor:pointer}
.before{background-image:var(--before)} .after{background-image:var(--after)}
.stage{background-size:100% 100%}
.change{padding:14px 0;border-top:1px solid var(--border,light-dark(#ddd,#333))}
.bar+.scroll{margin-bottom:16px}
.change p{margin:2px 0 10px 28px}
.pair{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,260px),1fr));gap:12px}
figure{margin:0} figcaption{font-size:12px;margin-top:4px}
.stands{list-style:none;margin:0;padding:14px 0 0;border-top:1px solid var(--border,light-dark(#ddd,#333));display:grid;gap:8px}
.stands li{display:flex;gap:10px;align-items:center} .stands img{image-rendering:pixelated;flex:none}
.stands b{font-weight:500}
"""
SCRIPT = """
const stage=document.querySelector('.stage'),[was,now]=document.querySelectorAll('.switch button');
const show=after=>{stage.className='stage '+(after?'after':'before');stage.setAttribute('aria-label',after?'The proposal':'The VI as it is');
was.setAttribute('aria-pressed',!after);now.setAttribute('aria-pressed',after)};
was.onclick=()=>show(false);now.onclick=()=>show(true);
document.querySelector('.scroll').onclick=()=>show(stage.classList.contains('before'));
"""


def page(title: str, before: Path, after: Path, size: tuple[int, int], changes: list[Change], stands: list[Stand]) -> str:
    """The HTML. `size` is the width and height that both pictures have."""
    w, h = size
    data = lambda png: f"data:image/png;base64,{base64.b64encode(png).decode()}"
    # small enough to read the icons still, else it scrolls
    stage = f'<div class="stage after" role="img" aria-label="The proposal" style="min-width:{w * 0.6:.0f}px;aspect-ratio:{w}/{h}"></div>'
    return f"""{HEAD}<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>{STYLE}:root{{--before:url({data(before.read_bytes())});--after:url({data(after.read_bytes())})}}</style>
<div class="bar"><h1>{html.escape(title)}</h1><div class="switch"><button aria-pressed="false">Before</button><button aria-pressed="true">After</button></div></div>
<div class="scroll">{stage}</div>
{"".join(_change(n, c, w, h) for n, c in enumerate(changes, 1))}
{_stands(stands, data)}
<script>{SCRIPT}</script></html>
"""


def _change(n: int, c: Change, w: int, h: int) -> str:
    top, left, bottom, right = c.box
    cw, ch = right - left, bottom - top
    at = lambda start, whole, part: 100 * start / (whole - part) if whole > part else 0
    # at most twice its size, more is a blur
    place = (f"max-width:{2 * cw}px;aspect-ratio:{cw}/{ch};background-size:{100 * w / cw:.2f}% {100 * h / ch:.2f}%;"
             f"background-position:{at(left, w, cw):.2f}% {at(top, h, ch):.2f}%")
    shot = lambda side: f'<figure><div class="shot {side.lower()}" role="img" aria-label="{side}" style="{place}"></div><figcaption>{side}</figcaption></figure>'
    return (f'<section class="change"><h2><b>{n}</b>{html.escape(c.title)}</h2><p class="quiet">{html.escape(c.why)}</p>'
            f'<div class="pair">{shot("Before")}{shot("After")}</div></section>')


def _stands(stands: list[Stand], data) -> str:
    line = lambda s: (f'<li><img src="{data(s.icon)}" alt="" width="32" height="32"><span><b>{html.escape(s.name)}</b> '
                      f'<span class="quiet">is still to be written{f", icon borrowed from {html.escape(s.borrowed)}" if s.borrowed else ""}</span></span></li>')
    return f'<ul class="stands">{"".join(map(line, stands))}</ul>' if stands else ""
