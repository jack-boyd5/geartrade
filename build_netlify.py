"""
Build the static copy of the site that Netlify hosts (the stakeholder links).

    python build_netlify.py

Writes netlify/index.html (main app) and netlify/dealer/index.html, both set
to talk to the Railway server below. Drag the netlify folder onto the
Netlify site's Deploys page to publish.
"""
from pathlib import Path

API_ORIGIN = "https://web-production-4615d.up.railway.app"

here = Path(__file__).resolve().parent
out = here / "netlify"
snippet = f'<script>window.GEARTRADE_API_ORIGIN = "{API_ORIGIN}";</script>\n'

for src, dest in [("geartrade.html", "index.html"), ("dealer-dashboard.html", "dealer/index.html")]:
    html = (here / src).read_text(encoding="utf-8")
    html = html.replace("<head>", "<head>\n" + snippet, 1)
    target = out / dest
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html, encoding="utf-8")
    print("wrote", target)
