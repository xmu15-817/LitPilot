"""检查前端一致性：JS 里 $("id") 引用的元素必须真的存在于 index.html。
这个检查不替代浏览器，但能挡住"改了 HTML 忘了改 JS"的低级错误（沙箱起不了 headless 浏览器）。"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
html = (ROOT / "web/index.html").read_text(encoding="utf-8")
js = (ROOT / "web/app.js").read_text(encoding="utf-8")
css = (ROOT / "web/style.css").read_text(encoding="utf-8")

ids = set(re.findall(r'id="([A-Za-z0-9_-]+)"', html))
used = set(re.findall(r'\$\("([A-Za-z0-9_-]+)"\)', js))
missing = sorted(used - ids)
unused = sorted(ids - used)

classes_css = set(re.findall(r"\.([a-zA-Z][a-zA-Z0-9_-]*)\s*[,{:]", css))
classes_html = set()
for attr in re.findall(r'class="([^"]+)"', html):
    classes_html.update(attr.split())
js_classes = set(re.findall(r'class="([^"]+)"', js))
for attr in js_classes:
    classes_html.update(w for w in attr.split() if not w.startswith("$"))

print(f"html ids={len(ids)} js refs={len(used)}")
print("JS 引用了但 HTML 里没有的 id:", missing or "无")
print("HTML 有但 JS 没用到的 id:", unused or "无")
print("HTML/JS 用了但 CSS 没定义的 class:", sorted(classes_html - classes_css) or "无")

if missing:
    raise SystemExit("FRONTEND MISMATCH")
print("FRONTEND OK")
