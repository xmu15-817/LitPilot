"""检查前端一致性：JS 里 $("id") 引用的元素必须真的存在，而且只出现在它自己的页面。

前端是两个真页面：``/`` = 开场页（``web/index.html``，不挂 JS），
``/app`` = 正式页（``web/app.html`` + ``web/app.js``）。所以 id 的判定基准是两页的并集，
再单独校验两页各自该有 / 不该有什么。这个检查不替代浏览器，但能挡住
"改了 HTML 忘了改 JS"和"把只属于开场页的元素写进正式页"这两类错误。
"""

import re
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
html_home = (ROOT / "web/index.html").read_text(encoding="utf-8")
html_app = (ROOT / "web/app.html").read_text(encoding="utf-8")
js = "\n".join((ROOT / f"web/{name}").read_text(encoding="utf-8") for name in ("app.js", "workbench.js", "theme-init.js", "recovery.js"))
css = "\n".join((ROOT / f"web/{name}").read_text(encoding="utf-8") for name in ("style.css", "workbench.css"))

ids = set()
for text in (html_home, html_app):
    ids |= set(re.findall(r'id="([A-Za-z0-9_-]+)"', text))
used = set(re.findall(r"(?:\$|el|fillList|renderStageTimings)\(['\"]([A-Za-z0-9_-]+)['\"]", js))
# Explicit selector hooks and accessible labels are real references too.
used |= set(re.findall(r"#[A-Za-z][A-Za-z0-9_-]*", js)) & {"#" + value for value in ids}
used = {value.lstrip("#") for value in used}
used |= set(re.findall(r'getElementById\(["\']([A-Za-z0-9_-]+)["\']\)', js))
for text in (html_home, html_app):
    for attr in re.findall(r'(?:aria-labelledby|aria-describedby|aria-controls|for)="([^"]+)"', text):
        used.update(attr.split())
# Dynamic review editor IDs are created in JS, not in the static page.
ids |= set(re.findall(r'id="([A-Za-z0-9_-]+)"', js))
missing = sorted(used - ids)
unused = sorted(ids - used)

problems: list[str] = []
expected_ids = json.loads((ROOT / "tests/fixtures/app_ids.json").read_text(encoding="utf-8"))
actual_ids = re.findall(r'id="([A-Za-z0-9_-]+)"', html_app)
if len(actual_ids) != len(set(actual_ids)):
    problems.append("正式页含重复 id")
if sorted(actual_ids) != expected_ids:
    problems.append("正式页 id 清单与快照不一致，请确认 DOM 契约后更新快照")

# 编码自检：一次 PowerShell 的 GBK 往返就能把整页中文写成乱码，而页面照样"能打开"，
# 只有肉眼看截图才会发现。这里提前拦住：出现 U+FFFD 或私用区字符就报错。
for name, text in (("web/index.html", html_home), ("web/app.html", html_app),
                   ("web/app.js", js), ("web/style.css", css)):
    bad = [c for c in text if ord(c) == 0xFFFD or 0xE000 <= ord(c) <= 0xF8FF]
    if bad:
        problems.append(f"{name} 里有 {len(bad)} 个乱码字符（编码被破坏，中文会显示成方块/怪字）")

classes_css = set(re.findall(r"\.([a-zA-Z][a-zA-Z0-9_-]*)\s*[,{:]", css))
classes_html = set()
for text in (html_home, html_app):
    for attr in re.findall(r'class="([^"]+)"', text):
        classes_html.update(attr.split())
for attr in re.findall(r'class="([^"]+)"', js):
    # 模板字符串里的 ${...} 不是 class 名，过滤掉，否则输出里全是噪声
    classes_html.update(w for w in attr.split() if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", w))

if missing:
    problems.append("JS 引用了但两页里都没有的 id: " + ", ".join(missing))
# 这些 class 故意不写独立样式：它们要么复用父级排版，要么只是给 JS 定位用的钩子。
# 列在这里是为了让"没定义的 class"这条检查只剩真问题，而不是每次都被噪声淹没。
ALLOW_UNSTYLED = {
    "brand-text",   # 品牌名，跟随 .brand 的排版
    "gate-title",   # 闸门标题，靠内部 <strong>/<span> 排版
    "find-cite", "find-code", "find-src",  # 复用 .mini / 默认行高的次要信息
    "j-block",      # 研究判断的分块，间距由父级控制
}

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
            for m in re.findall(r"/web/style\.css\?v=([A-Za-z0-9_-]+)", text)}
for label, text in (("开场页", html_home), ("正式页", html_app)):
    if "/web/style.css" not in text:
        problems.append(f"{label}没有引入 style.css")
if len(versions) > 1:
    problems.append(f"两页引用的样式版本不一致: {sorted(versions)}")

# 版面归属：三栏定死了各自的职责，挪错位置肉眼很难发现，这里用结构断言兜住。
_sidebar = html_app.index('<aside class="sidebar">')
_sidebar_end = html_app.index("</aside>", _sidebar)
if not (_sidebar < html_app.index('id="modules"') < _sidebar_end):
    problems.append("模块与会话列表应该在左栏（<aside class=\"sidebar\">）里")
if not (_sidebar < html_app.index('id="settingsBtn"') < _sidebar_end):
    problems.append("「模型设置」应该固定在左栏底部")
if 'id="runs"' not in html_app:
    problems.append("右栏缺少「本轮详情」容器（#runs）")
if 'id="verifyBlock" hidden' not in html_app:
    problems.append("核对卡片应该默认隐藏，只在核对模式下显示")
if 'id="stepsCard" hidden' not in html_app or 'id="resultsCard" hidden' not in html_app:
    problems.append("步骤卡与结论卡都应该默认隐藏，由 JS 按状态显示")
if "模型设置" in html_home:
    problems.append("开场页不该出现「模型设置」")

print(f"home ids={len(re.findall(r'id=', html_home))} "
      f"app ids={len(re.findall(r'id=', html_app))} js refs={len(used)}")
print("JS 引用了但两页里都没有的 id:", missing or "无")
print("两页有但 JS 没用到的 id:", unused or "无")
print("HTML/JS 用了但 CSS 没定义的 class:", sorted(classes_html - classes_css - ALLOW_UNSTYLED) or "无")
print("页面归属检查:", "通过" if not problems else "失败")

for p in problems:
    print("  -", p)

if problems:
    raise SystemExit("FRONTEND MISMATCH")
print("FRONTEND OK")
