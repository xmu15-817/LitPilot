"""检查前端一致性：JS 里 $("id") 引用的元素必须真的存在，而且只出现在它自己的页面。

前端是两个真页面：``/`` = 开场页（``web/index.html``，不挂 JS），
``/app`` = 正式页（``web/app.html`` + ``web/app.js``）。所以 id 的判定基准是两页的并集，
再单独校验两页各自该有 / 不该有什么。这个检查不替代浏览器，但能挡住
"改了 HTML 忘了改 JS"和"把只属于开场页的元素写进正式页"这两类错误。
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
html_home = (ROOT / "web/index.html").read_text(encoding="utf-8")
html_app = (ROOT / "web/app.html").read_text(encoding="utf-8")
js = (ROOT / "web/app.js").read_text(encoding="utf-8")
css = (ROOT / "web/style.css").read_text(encoding="utf-8")

ids = set()
for text in (html_home, html_app):
    ids |= set(re.findall(r'id="([A-Za-z0-9_-]+)"', text))
used = set(re.findall(r'\$\("([A-Za-z0-9_-]+)"\)', js))
missing = sorted(used - ids)
unused = sorted(ids - used)

classes_css = set(re.findall(r"\.([a-zA-Z][a-zA-Z0-9_-]*)\s*[,{:]", css))
classes_html = set()
for text in (html_home, html_app):
    for attr in re.findall(r'class="([^"]+)"', text):
        classes_html.update(attr.split())
for attr in re.findall(r'class="([^"]+)"', js):
    classes_html.update(w for w in attr.split() if not w.startswith("$"))

problems: list[str] = []
if missing:
    problems.append("JS 引用了但两页里都没有的 id: " + ", ".join(missing))

# 开场页右上角必须有「安装客户端」；正式页不该出现它（它属于开场页，不是常驻工具）
if 'class="install"' not in html_home:
    problems.append("开场页缺少「安装客户端」按钮")
if 'class="install"' in html_app:
    problems.append("正式页不该出现「安装客户端」（它只属于开场页）")

# 正式页必须挂 app.js；开场页没有交互，不该挂
if "/web/app.js" not in html_app:
    problems.append("正式页没有引入 app.js")
if "/web/app.js" in html_home:
    problems.append("开场页不该引入 app.js")

# 两页都必须引到同一份样式表（版本号要一致，否则会各自缓存一份旧样式）
versions = {m for text in (html_home, html_app)
            for m in re.findall(r"/web/style\.css\?v=(\d+)", text)}
for label, text in (("开场页", html_home), ("正式页", html_app)):
    if "/web/style.css" not in text:
        problems.append(f"{label}没有引入 style.css")
if len(versions) > 1:
    problems.append(f"两页引用的样式版本不一致: {sorted(versions)}")

# 版面归属：功能切换必须在内容列里（左端与输入卡片对齐），不能在顶栏正中；
# 「模型设置」在顶栏最右端，且只出现在正式页。这三条都是被改错过的地方。
_header_end = html_app.index("</header>")
_modes_at = html_app.index('id="modes"')
if _modes_at < _header_end:
    problems.append("功能切换应该放在内容区（顶栏之后），现在还在顶栏里")
if _modes_at < html_app.index('<main class="doc">'):
    problems.append('功能切换应该在 <main class="doc"> 里，才能与输入卡片左端对齐')
if 'id="settingsBtn"' not in html_app[:_header_end]:
    problems.append("「模型设置」按钮应该在顶栏里")
if '<span>模型设置</span>' not in html_app:
    problems.append("「模型设置」按钮缺少文字标签")
if "模型设置" in html_home:
    problems.append("开场页不该出现「模型设置」")

print(f"home ids={len(re.findall(r'id=', html_home))} "
      f"app ids={len(re.findall(r'id=', html_app))} js refs={len(used)}")
print("JS 引用了但两页里都没有的 id:", missing or "无")
print("两页有但 JS 没用到的 id:", unused or "无")
print("HTML/JS 用了但 CSS 没定义的 class:", sorted(classes_html - classes_css) or "无")
print("页面归属检查:", "通过" if not problems else "失败")

for p in problems:
    print("  ✗", p)

if problems:
    raise SystemExit("FRONTEND MISMATCH")
print("FRONTEND OK")
