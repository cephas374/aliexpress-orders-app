from pathlib import Path
import re
raw = Path("data/scrape_raw")
# search for the class across raw HTML
hits = 0
files = sorted(raw.glob("orders_page_*.html"))[:50]
detail_files = list(raw.rglob("*.html"))
print("html files", len(list(raw.rglob("*.html"))))
for fp in sorted(raw.rglob("*.html")):
    t = fp.read_text(encoding="utf-8", errors="ignore")
    if "order-detail-item-content-img" in t:
        hits += 1
        print("HIT", fp.name, t.count("order-detail-item-content-img"))
        # sample bg urls
        for m in re.finditer(r'order-detail-item-content-img[^>]{0,200}', t):
            print(" ", m.group(0)[:180])
            break
        if hits >= 5:
            break
print("files with class", hits)
# also check list class
c_list = 0
for fp in files:
    t = fp.read_text(encoding="utf-8", errors="ignore")
    if "order-item-content-img" in t:
        c_list += 1
print("list pages with order-item-content-img", c_list, "of", len(files))
