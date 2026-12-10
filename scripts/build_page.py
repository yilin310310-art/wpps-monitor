# -*- coding: utf-8 -*-
"""
讀取 data/wpps/ 底下所有事件的所有快照，以及 data/countymax/latest.json，
產生一份 docs/index.html 靜態網頁。

呈現邏輯（依需求調整版）：
  - 每個事件依「總雨量預測時效區間文字」分成多個區塊(block)：
      時效沒變 -> 沿用同一區塊，往右加報次欄
      時效變了(氣象署改了預測起訖日期) -> 開一個新區塊，放在最右邊，
      之後新報次都加進這個最新區塊
  - 每個區塊獨立呈現：分區欄 + 該區塊所有報次(各拆平地/山區) + 一欄觀測雨量
  - 舊區塊不會再有新報次，但觀測雨量會持續更新，直到該區塊自己的時效
    結束時間到了為止，之後凍結（存成 _frozen_observed.json，不再跟著即時資料變動）
  - 跟前一報同一格比較：數值上修＝紅字，下修＝藍字，相同＝黑字
  - 24小時雨量預測持續存檔但不顯示於本頁
"""
import glob
import itertools
import json
import os
import re
import sys
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import WPPS_DATA_DIR, COUNTYMAX_DATA_DIR, DOCS_DIR, EXPECTED_AREAS

TW_TZ = timezone(timedelta(hours=8))
DURATION_ORDER = ["本日累積", "2日累積", "3日累積", "4日累積", "5日累積"]


def _load_event_snapshots(event_dir: str):
    files = sorted(f for f in glob.glob(os.path.join(event_dir, "*.json"))
                    if not os.path.basename(f).startswith("_"))
    snapshots = []
    for fp in files:
        with open(fp, encoding="utf-8") as f:
            snapshots.append(json.load(f))
    return snapshots


def _report_header_class(snap):
    ct = snap.get("change_type", "")
    if ct == "new_report":
        return "hdr-new"
    if ct == "same_report_modified":
        return "hdr-modified"
    return "hdr-first"


def _parse_num_range(text):
    """把 '80 - 150' / '< 80' / '-' 這種文字轉成 (min, max) 數字區間，供比大小用"""
    if text is None:
        return None
    text = text.strip()
    if text in ("-", "", "--"):
        return None
    m = re.match(r"<\s*([\d.]+)", text)
    if m:
        return (0.0, float(m.group(1)))
    m = re.match(r"([\d.]+)\s*-\s*([\d.]+)", text)
    if m:
        return (float(m.group(1)), float(m.group(2)))
    m = re.search(r"[\d.]+", text)
    if m:
        v = float(m.group(0))
        return (v, v)
    return None


def _compare_class(old_text, new_text):
    """回傳 'up'（紅字，上修）/ 'down'（藍字，下修）/ ''（黑字，相同或無法比較）"""
    old_r = _parse_num_range(old_text)
    new_r = _parse_num_range(new_text)
    if old_r is None or new_r is None:
        return ""
    if new_r > old_r:
        return "up"
    if new_r < old_r:
        return "down"
    return ""


def _resolve_year(month, day, hour, now):
    """從月/日/時猜出正確的年份（處理跨年邊界），回傳最接近now的datetime"""
    hour = min(hour, 23)
    candidates = []
    for y in (now.year - 1, now.year, now.year + 1):
        try:
            candidates.append(datetime(y, month, day, hour, tzinfo=TW_TZ))
        except ValueError:
            continue
    if not candidates:
        return None
    return min(candidates, key=lambda d: abs((d - now).total_seconds()))


def _parse_period_start(period_text, now):
    """從 '自08月23日00時至8月25日24時止' 這種文字抓出起始時間"""
    if not period_text:
        return None
    m = re.search(r"自\s*(\d{1,2})月(\d{1,2})日(\d{1,2})時", period_text)
    if not m:
        return None
    month, day, hour = (int(x) for x in m.groups())
    return _resolve_year(month, day, hour, now)


def _parse_period_end(period_text, now):
    """從 '自08月23日00時至8月25日24時止' 這種文字抓出結束時間（處理24時=隔天0時）"""
    if not period_text:
        return None
    m = re.search(r"至\s*(\d{1,2})月(\d{1,2})日(\d{1,2})時", period_text)
    if not m:
        return None
    month, day, hour = (int(x) for x in m.groups())
    extra_day = 0
    if hour >= 24:
        extra_day = 1
        hour -= 24
    dt = _resolve_year(month, day, hour, now)
    if dt is None:
        return None
    return dt + timedelta(days=extra_day)


def _pick_duration_label(elapsed_days):
    """依經過天數挑累積時段標籤：當天用本日累積，之後每過一天多一天累積，5日封頂"""
    idx = max(0, min(elapsed_days, len(DURATION_ORDER) - 1))
    return DURATION_ORDER[idx]


def _load_countymax_latest():
    latest_path = os.path.join(COUNTYMAX_DATA_DIR, "latest.json")
    if not os.path.exists(latest_path):
        return None
    with open(latest_path, encoding="utf-8") as f:
        return json.load(f)


def _group_into_blocks(snapshots, table_key):
    """依總雨量預測的時效區間文字分組，時效文字相同視為同一區塊"""
    blocks = []
    for snap in snapshots:
        period = (snap.get(table_key) or {}).get("period", "")
        if blocks and blocks[-1]["period"] == period:
            blocks[-1]["snapshots"].append(snap)
        else:
            blocks.append({"period": period, "snapshots": [snap]})
    return blocks


def _load_frozen_store(event_dir):
    path = os.path.join(event_dir, "_frozen_observed.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {}


def _save_frozen_store(event_dir, store):
    path = os.path.join(event_dir, "_frozen_observed.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)


def _get_observed_for_block(period_text, now, countymax_data, frozen_store):
    """
    回傳 (counties_dict, label文字, 觀測時間範圍文字, 是否已凍結)
    判斷純粹只看「這個區塊自己的時效有沒有結束」，跟它是不是目前最新的區塊無關：
    氣象署可能停在最後一報很久都不再更新（例如事件已經結束），這種情況下
    即使是「最新（唯一）區塊」，時效到了也要照樣凍結，不能一直用現在時間去反推。
    """
    frozen = frozen_store.get(period_text)
    if frozen is not None:
        return frozen["counties"], frozen["label"], frozen.get("range_text", ""), True

    start = _parse_period_start(period_text, now)
    elapsed_days = (now - start).days if start else 0
    label = _pick_duration_label(elapsed_days)
    counties = {}
    range_text = ""
    if countymax_data:
        dur = countymax_data.get("durations", {}).get(label, {})
        counties = dur.get("counties", {})
        p = dur.get("period", {})
        if p.get("timefrom"):
            range_text = f"{p.get('timefrom','')}~{p.get('timeto','')}"

    block_end = _parse_period_end(period_text, now)
    if block_end is not None and now >= block_end:
        # 時效剛結束，用目前這次算出來的觀測值定案凍結
        frozen_store[period_text] = {
            "counties": counties, "label": label, "range_text": range_text,
            "frozen_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
        return counties, label, range_text, True

    return counties, label, range_text, False


def _clean_publish_time(text):
    """把 '發布時間：115年08月23日19時00分(加報)' 簡化成 '115年08月23日19時00分'"""
    if not text:
        return text
    text = text.replace("發布時間：", "").strip()
    text = re.sub(r"[（(][^）)]*[）)]\s*$", "", text).strip()
    return text


def _mark_duplicates(snapshots, table_key, group_counter):
    """
    依「清理過的發布時間文字」+「各分區數值」判斷每一報要不要顯示：
      - 跟上一筆『有顯示』的報次時間相同、內容也完全相同 -> 預設隱藏（可展開查看）
      - 時間不同，或時間相同但內容有任何差異 -> 顯示（顏色邏輯沿用 _report_header_class）
    回傳一個 list，每個元素是 dict：
      snap / tbl / pub / areas_data / hidden / group（隱藏報次所屬的展開群組id）
    """
    entries = []
    prev_visible_pub = None
    prev_visible_areas = None
    for snap in snapshots:
        tbl = snap.get(table_key) or {}
        pub = _clean_publish_time(tbl.get("publish_time", ""))
        areas_data = tbl.get("areas", {})
        is_dup = (
            prev_visible_pub is not None
            and pub == prev_visible_pub
            and areas_data == prev_visible_areas
        )
        entries.append({
            "snap": snap, "tbl": tbl, "pub": pub, "areas_data": areas_data,
            "hidden": is_dup, "group": None, "dup_count": 0,
        })
        if not is_dup:
            prev_visible_pub = pub
            prev_visible_areas = areas_data

    last_visible_idx = None
    for idx, e in enumerate(entries):
        if not e["hidden"]:
            last_visible_idx = idx
        else:
            anchor = entries[last_visible_idx]
            if anchor["group"] is None:
                anchor["group"] = f"g{next(group_counter)}"
            anchor["dup_count"] += 1
            e["group"] = anchor["group"]
    return entries


def _render_block(block, table_key, countymax_data, now, frozen_store, group_counter):
    period_text = block["period"]
    snapshots = block["snapshots"]

    areas = list(EXPECTED_AREAS)
    seen = set(areas)
    for snap in snapshots:
        for a in (snap.get(table_key) or {}).get("areas", {}):
            if a not in seen:
                areas.append(a)
                seen.add(a)

    observed_counties, observed_label, observed_range, is_frozen = _get_observed_for_block(
        period_text, now, countymax_data, frozen_store
    )
    frozen_tag = "（已定案）" if is_frozen else "（更新中）"

    entries = _mark_duplicates(snapshots, table_key, group_counter)

    html = ['<div class="block-card"><table class="cmp-table">']
    html.append(f"<caption>{period_text}</caption>")
    html.append("<tr><th class='sticky-col' rowspan='2'>分區</th>")
    for e in entries:
        cls = _report_header_class(e["snap"])
        dup_cls = " dup-col" if e["hidden"] else ""
        style = " style='display:none;'" if e["hidden"] else ""
        grp_attr = f" data-grp='{e['group']}'" if e["hidden"] else ""
        toggle_html = ""
        if (not e["hidden"]) and e["group"]:
            toggle_html = (
                f"<br><a href='javascript:void(0)' class='dup-toggle' "
                f"onclick=\"toggleDup(this, '{e['group']}')\" "
                f"data-count='{e['dup_count']}'>顯示 {e['dup_count']} 筆相同報次 ▸</a>"
            )
        html.append(
            f"<th class='{cls}{dup_cls}'{style}{grp_attr} colspan='2'>{e['pub']}{toggle_html}</th>"
        )
    obs_sub = f"<br><span class='period'>{observed_range}</span>" if observed_range else ""
    html.append(
        f"<th class='hdr-observed' rowspan='2'>觀測雨量<br>"
        f"<span class='period'>({observed_label}){frozen_tag}{obs_sub}</span></th>"
    )
    html.append("</tr><tr>")
    for e in entries:
        dup_cls = " dup-col" if e["hidden"] else ""
        style = " style='display:none;'" if e["hidden"] else ""
        grp_attr = f" data-grp='{e['group']}'" if e["hidden"] else ""
        html.append(f"<th class='sub-hdr{dup_cls}'{style}{grp_attr}>平地</th>")
        html.append(f"<th class='sub-hdr{dup_cls}'{style}{grp_attr}>山區</th>")
    html.append("</tr>")

    for area in areas:
        html.append(f"<tr><td class='sticky-col'>{area}</td>")
        prev_areas_data = None
        for e in entries:
            areas_data = e["areas_data"]
            curr = areas_data.get(area, {"平地": "-", "山區": "-"})
            prev = prev_areas_data.get(area) if prev_areas_data else None

            plain_val = curr.get("平地", "-")
            mtn_val = curr.get("山區", "-")
            plain_cls = _compare_class(prev.get("平地") if prev else None, plain_val) if prev else ""
            mtn_cls = _compare_class(prev.get("山區") if prev else None, mtn_val) if prev else ""

            dup_cls = " dup-col" if e["hidden"] else ""
            style = " style='display:none;'" if e["hidden"] else ""
            grp_attr = f" data-grp='{e['group']}'" if e["hidden"] else ""

            html.append(f"<td class='{plain_cls}{dup_cls}'{style}{grp_attr}>{plain_val}</td>")
            html.append(f"<td class='{mtn_cls}{dup_cls}'{style}{grp_attr}>{mtn_val}</td>")
            prev_areas_data = areas_data

        obs_rain = observed_counties.get(area, {}).get("rain")
        html.append(f"<td class='obs-col'>{obs_rain if obs_rain is not None else '-'}</td>")
        html.append("</tr>")
    html.append("</table></div>")
    return "\n".join(html)


def _render_event(event_dir, snapshots, table_key, title, countymax_data, now, group_counter):
    if not snapshots:
        return f"<p>（目前尚無{title}資料）</p>"

    blocks = _group_into_blocks(snapshots, table_key)
    frozen_store = _load_frozen_store(event_dir)
    before = json.dumps(frozen_store, sort_keys=True)

    html = [f"<h3>{title}</h3>", '<div class="blocks-row">']
    for i, block in enumerate(blocks):
        html.append(_render_block(block, table_key, countymax_data, now, frozen_store, group_counter))
    html.append("</div>")

    after = json.dumps(frozen_store, sort_keys=True)
    if after != before:
        _save_frozen_store(event_dir, frozen_store)

    return "\n".join(html)


PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="UTF-8">
<title>雨量預報歷次報次比對</title>
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<style>
  body {{ font-family: "Noto Sans TC", "Microsoft JhengHei", sans-serif; margin: 20px; background:#f5f6f8; color:#222; }}
  h1 {{ font-size: 1.4rem; }}
  h2 {{ margin-top: 2.5rem; border-bottom: 2px solid #ccc; padding-bottom: 4px; }}
  h3 {{ margin-top: 1.5rem; }}
  .muted {{ color:#777; font-size:0.85rem; }}
  .toolbar {{ margin-bottom: 16px; display:flex; gap:10px; align-items:center; flex-wrap:wrap; }}
  .toolbar button {{
    background:#2c6ecb; color:#fff; border:none; border-radius:6px;
    padding:8px 16px; font-size:0.9rem; cursor:pointer;
  }}
  .toolbar button:disabled {{ background:#9ab3d9; cursor:wait; }}
  .event-tabs {{ margin-bottom: 12px; display:flex; gap:8px; flex-wrap:wrap; }}
  .event-tab {{
    background:#e9edf2; color:#333; border:1px solid #ccc; border-radius:6px;
    padding:8px 14px; font-size:0.88rem; cursor:pointer;
  }}
  .event-tab.active {{ background:#2c6ecb; color:#fff; border-color:#2c6ecb; font-weight:bold; }}
  .blocks-row {{ display:flex; gap:16px; overflow-x:auto; align-items:flex-start; padding-bottom:8px; }}
  .block-card {{ flex:0 0 auto; }}
  table.cmp-table {{ border-collapse: collapse; font-size:0.82rem; white-space:nowrap; }}
  table.cmp-table caption {{ text-align:left; font-weight:bold; padding:4px 2px; font-size:0.85rem; }}
  table.cmp-table th, table.cmp-table td {{ border:1px solid #ccc; padding:4px 8px; text-align:center; }}
  table.cmp-table th {{ background:#e9edf2; }}
  th.sub-hdr {{ font-weight:normal; font-size:0.78rem; }}
  .sticky-col {{ position:sticky; left:0; background:#f5f6f8; z-index:2; font-weight:bold; }}
  tr th.sticky-col {{ z-index:3; }}
  td.up {{ color:#c00; font-weight:bold; }}
  td.down {{ color:#06c; font-weight:bold; }}
  td.obs-col {{ background:#f7f9e8; font-weight:bold; }}
  table.cmp-table th.hdr-new {{ background:#d6e8ff; }}
  table.cmp-table th.hdr-modified {{ background:#ffe6c2; }}
  table.cmp-table th.hdr-first {{ background:#e9edf2; }}
  table.cmp-table th.hdr-observed {{ background:#eef4d8; }}
  .dup-toggle {{ font-size:0.68rem; font-weight:normal; color:#2c6ecb; text-decoration:underline; cursor:pointer; }}
  .period {{ font-weight:normal; font-size:0.72rem; color:#555; }}
  .legend span {{ display:inline-block; margin-right:16px; padding:2px 8px; border-radius:4px; font-size:0.8rem; }}
  footer {{ margin-top:3rem; font-size:0.75rem; color:#999; }}
</style>
</head>
<body>
<div class="toolbar">
  <button id="downloadBtn" onclick="downloadAsImage()">下載完整圖片</button>
</div>
<div id="capture-area">
<h1>颱風/豪雨事件 雨量預報歷次報次比對</h1>
<p class="muted">產生時間：{generated_at}（每10分鐘自動更新，資料來源：交通部中央氣象署）</p>
<div class="legend">
  <span style="background:#e9edf2;">灰底表頭 = 首筆快照</span>
  <span style="background:#d6e8ff;">藍底表頭 = 新一報</span>
  <span style="background:#ffe6c2;">橘底表頭 = 同報時效/內容被事後修改</span>
  <span style="color:#c00;">紅字 = 與前一報相比預報上修</span>
  <span style="color:#06c;">藍字 = 與前一報相比預報下修</span>
  <span style="background:#eef4d8;">觀測雨量欄 = 依區塊時效自動挑選累積時段，時效結束後定案凍結</span>
  <span>「顯示N筆相同報次」= 同一時間且內容完全相同的重複報次，預設收合，點擊可展開查看</span>
</div>
<p class="muted">說明：氣象署變更「總雨量預測時效區間」時會自動另開一個區塊（見下方橫向排列的表格），
舊區塊不再新增預報報次，但觀測雨量會持續更新直到該區塊時效結束為止，屆時定案不再變動。</p>
<div class="event-tabs">
{event_tabs}
</div>
{event_sections}
<footer>本頁為自動化擷取結果，僅供內部情資參考，正式資料請以中央氣象署官方發布為準。（24小時雨量預測資料持續存檔，暫未於本頁顯示）</footer>
</div>
<script src="https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"></script>
<script>
function toggleDup(link, grp) {{
  var cells = document.querySelectorAll('[data-grp="' + grp + '"]');
  var willShow = link.textContent.indexOf('顯示') === 0;
  cells.forEach(function(el) {{ el.style.display = willShow ? '' : 'none'; }});
  var count = link.getAttribute('data-count');
  link.textContent = willShow ? ('收合 ' + count + ' 筆相同報次 ▾') : ('顯示 ' + count + ' 筆相同報次 ▸');
}}

function showEvent(slug) {{
  document.querySelectorAll('.event-section').forEach(el => {{ el.style.display = 'none'; }});
  const target = document.getElementById('event-' + slug);
  if (target) target.style.display = 'block';
  document.querySelectorAll('.event-tab').forEach(el => {{ el.classList.remove('active'); }});
  const btn = document.querySelector(`[data-target="event-${{slug}}"]`);
  if (btn) btn.classList.add('active');
}}

async function downloadAsImage() {{
  const btn = document.getElementById('downloadBtn');
  const originalText = btn.textContent;
  btn.disabled = true;
  btn.textContent = '產生圖片中...';

  // 複製一份內容到畫面外，讓它完全不受目前畫面版面/捲動限制地自然展開，
  // 這樣截圖一定是完整內容，不會受限於目前瀏覽器視窗大小
  const original = document.getElementById('capture-area');
  const clone = original.cloneNode(true);
  clone.id = 'capture-area-clone';
  clone.style.position = 'absolute';
  clone.style.left = '-99999px';
  clone.style.top = '0';
  clone.style.width = 'max-content';
  clone.style.display = 'inline-block';
  clone.querySelectorAll('.blocks-row').forEach(el => {{
    el.style.overflow = 'visible';
    el.style.display = 'inline-flex';
  }});
  document.body.appendChild(clone);

  // 被收合隱藏的「相同報次」欄位不會出現在圖片裡，截圖前直接從複製品移除，
  // 避免上千個隱藏格拖慢 html2canvas，也避免它們干擾寬度計算
  clone.querySelectorAll('[data-grp]').forEach(el => {{
    if (el.style.display === 'none') el.remove();
  }});
  clone.querySelectorAll('.dup-toggle').forEach(el => {{ el.remove(); }});

  // 截圖用的複製品沒有捲動環境，sticky定位在這裡會失控（跑到最右邊、擠壓其他欄寬），
  // 截圖前先把它們改成普通定位，只影響這份複製品，不影響原本網頁的捲動效果
  clone.querySelectorAll('.sticky-col').forEach(el => {{
    el.style.position = 'static';
    el.style.left = 'auto';
  }});

  // 強制瀏覽器重新計算版面，確保接下來讀到的是展開後的真實寬高
  void clone.offsetHeight;
  // 寬度取「內容實際最右緣」與 scrollWidth 的較大值，再多留邊距，
  // 避免不同電腦字體寬度不同而把最右邊的觀測雨量欄切掉
  let rightEdge = Math.max(clone.scrollWidth, Math.ceil(clone.getBoundingClientRect().width));
  clone.querySelectorAll('table').forEach(el => {{
    rightEdge = Math.max(rightEdge, Math.ceil(el.getBoundingClientRect().width) + 24);
  }});
  // 先用比內容寬很多的畫布完整畫出來（多留600px緩衝），
  // 再依截圖當下實際量到的內容寬度裁切，避免不同電腦排版差異造成右側被切掉
  const BUFFER = 600;
  const measuredWidth = rightEdge + 32;
  const fullWidth = measuredWidth + BUFFER;
  const fullHeight = clone.scrollHeight + 8;
  clone.style.width = fullWidth + 'px';
  const scale = Math.min(2, 16000 / fullWidth);
  let realWidth = fullWidth;

  try {{
    const canvas0 = await html2canvas(clone, {{
      backgroundColor: '#f5f6f8',
      scale: scale,
      useCORS: true,
      width: fullWidth,
      height: fullHeight,
      windowWidth: fullWidth,
      windowHeight: fullHeight,
      onclone: (doc) => {{
        const c = doc.getElementById('capture-area-clone');
        if (!c) return;
        let w = 0;
        c.querySelectorAll('table').forEach(t => {{
          const card = t.closest('.block-card') || t;
          w = Math.max(w, card.offsetLeft + card.offsetWidth, t.offsetLeft + t.offsetWidth);
        }});
        c.querySelectorAll('.blocks-row').forEach(r => {{ w = Math.max(w, r.scrollWidth); }});
        if (w > 0) realWidth = Math.max(measuredWidth, w + 32);
      }},
    }});
    const cropW = Math.min(canvas0.width, Math.ceil(realWidth * scale));
    const canvas = document.createElement('canvas');
    canvas.width = cropW;
    canvas.height = canvas0.height;
    canvas.getContext('2d').drawImage(canvas0, 0, 0);
    const link = document.createElement('a');
    const ts = new Date().toISOString().slice(0, 19).replace(/[-:T]/g, '');
    const activeTab = document.querySelector('.event-tab.active');
    const eventLabel = activeTab ? activeTab.textContent.trim() : '雨量預報比對';
    link.download = `${{eventLabel}}_${{ts}}.png`;
    link.href = canvas.toDataURL('image/png');
    link.click();
  }} catch (err) {{
    alert('產生圖片失敗，請改用瀏覽器內建的截圖功能：' + err.message);
  }} finally {{
    document.body.removeChild(clone);
    btn.disabled = false;
    btn.textContent = originalText;
  }}
}}
</script>
</body>
</html>
"""


def build():
    os.makedirs(DOCS_DIR, exist_ok=True)
    event_dirs = sorted(
        d for d in glob.glob(os.path.join(WPPS_DATA_DIR, "*")) if os.path.isdir(d)
    )
    now = datetime.now(TW_TZ)
    countymax_data = _load_countymax_latest()
    group_counter = itertools.count()

    # 先把每個事件的資料準備好，並依「最後一筆快照時間」排序，最新的事件排最前面
    events = []
    for event_dir in event_dirs:
        event_name = os.path.basename(event_dir)
        snapshots = _load_event_snapshots(event_dir)
        if not snapshots:
            continue
        last_fetched = snapshots[-1].get("fetched_at", "")
        events.append({
            "slug": event_name,
            "display_name": (snapshots[-1].get("all_precip") or {}).get("event_name") or event_name,
            "snapshots": snapshots,
            "event_dir": event_dir,
            "last_fetched": last_fetched,
        })
    events.sort(key=lambda e: e["last_fetched"], reverse=True)

    tabs_html = []
    sections_html = []
    for i, ev in enumerate(events):
        active = "active" if i == 0 else ""
        display = "block" if i == 0 else "none"
        tabs_html.append(
            f"<button class='event-tab {active}' data-target='event-{ev['slug']}' "
            f"onclick=\"showEvent('{ev['slug']}')\">{ev['display_name']}</button>"
        )
        body = _render_event(ev["event_dir"], ev["snapshots"], "all_precip", "總雨量預測",
                              countymax_data, now, group_counter)
        sections_html.append(
            f"<div class='event-section' id='event-{ev['slug']}' style='display:{display};'>"
            f"<h2>{ev['display_name']}</h2>{body}</div>"
        )

    if not events:
        tabs_html.append("<span class='muted'>目前沒有進行中的事件</span>")
        sections_html.append("<p>目前沒有進行中的事件資料。</p>")

    html = PAGE_TEMPLATE.format(
        generated_at=now.strftime("%Y-%m-%d %H:%M:%S"),
        event_tabs="\n".join(tabs_html),
        event_sections="\n".join(sections_html),
    )

    out_path = os.path.join(DOCS_DIR, "index.html")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    return out_path


if __name__ == "__main__":
    p = build()
    print(f"已產生：{p}")
