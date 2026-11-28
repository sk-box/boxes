#!/usr/bin/env python3
"""Zero-dependency Decision Card HTML renderer for Orca inline visuals (`::orca-visual`).

Reads a compact JSON spec (from stdin or --input), enriches status counts from
`.factory/tasks.json`, writes a self-contained Orca-themed HTML file into
`ORCA_CHAT_SCRATCH_DIR` (or --out-dir), and prints the `::orca-visual{...}` directive.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from factory import tasks


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=True)


def _load_task_counts(repo: str | None) -> dict[str, int]:
    return tasks.counts(Path(repo).resolve() if repo else None)


def render_html(spec: dict[str, Any], counts: dict[str, int]) -> str:
    title = spec.get("title") or "判断待ち"
    repo_label = spec.get("project") or ""
    decisions = spec.get("decisions") or []
    running = spec.get("runningCount", counts.get("running", 0))
    ready = spec.get("readyCount", counts.get("ready", 0))

    cards_html: list[str] = []
    defaults: dict[str, str] = {}

    for idx, dec in enumerate(decisions, 1):
        gid = f"d{idx}"
        q_title = _esc(dec.get("title") or f"判断 {idx}")
        tag = _esc(dec.get("tag") or "")
        summary_lines = dec.get("summary") or []
        if isinstance(summary_lines, str):
            summary_lines = [summary_lines]
        summary_html = "<br>".join(_esc(line) for line in summary_lines)

        choices = dec.get("choices") or []
        norm_choices: list[tuple[str, str, Optional[bool]]] = []
        for ch in choices:
            if isinstance(ch, str):
                norm_choices.append((ch, f"{idx}は「{ch}」で進めて。", None))
            else:
                label = str(ch.get("label") or "")
                reply = str(ch.get("reply") or f"{idx}は「{label}」で進めて。")
                rec_val = bool(ch["recommended"]) if "recommended" in ch else None
                norm_choices.append((label, reply, rec_val))

        explicit_rec = next((i for i, (_, _, r) in enumerate(norm_choices) if r is True), None)
        any_explicit = any(r is not None for _, _, r in norm_choices)
        default_idx = explicit_rec if explicit_rec is not None else 0

        choice_btns: list[str] = []
        for c_idx, (label, reply, rec_val) in enumerate(norm_choices):
            is_rec = (rec_val is True) if any_explicit else (c_idx == 0)
            is_sel = c_idx == default_idx
            if is_sel:
                defaults[gid] = reply
            sel_cls = " selected" if is_sel else ""
            rec_html = ' <span class="rec">(推奨)</span>' if is_rec else ""
            choice_btns.append(
                f'<button class="choice-btn{sel_cls}" data-val="{_esc(reply)}">{_esc(label)}{rec_html}</button>'
            )

        details_lines = dec.get("details") or []
        if isinstance(details_lines, str):
            details_lines = [details_lines]
        details_html = ""
        if details_lines:
            body = "<br>".join(_esc(line) for line in details_lines)
            details_html = f'<details><summary>詳細を見る</summary><div class="detail-body">{body}</div></details>'

        tag_html = f'<span class="tag">{tag}</span>' if tag else ""
        cards_html.append(
            f"""  <div class="card">
    <div class="card-head"><div class="card-title">{q_title}</div>{tag_html}</div>
    {"<div class='summary'>" + summary_html + "</div>" if summary_html else ""}
    <div class="choices" data-group="{gid}">{"".join(choice_btns)}</div>
    {details_html}
  </div>"""
        )

    defaults_json = json.dumps(defaults, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{_esc(title)}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: var(--background, #ffffff);
    color: var(--foreground, #171717);
    font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "Hiragino Sans", "Noto Sans JP", sans-serif);
    font-size: 13px; line-height: 1.5; padding: 14px;
  }}
  .wrap {{ max-width: 780px; margin: 0 auto; display: flex; flex-direction: column; gap: 11px; }}
  .strip {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
    padding: 7px 11px; background: var(--muted, #f4f4f5);
    border: 1px solid var(--border, #e5e5e5); border-radius: var(--radius, 8px); font-size: 11.5px;
  }}
  .strip-left {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
  .badge {{
    display: inline-flex; align-items: center; gap: 5px;
    padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700;
    background: var(--card, #ffffff); border: 1px solid var(--border, #e5e5e5);
  }}
  .dot {{ width: 7px; height: 7px; border-radius: 50%; display: inline-block; }}
  .dw {{ background: var(--chart-3, #f59e0b); }}
  .dr {{ background: var(--chart-1, #2563eb); }}
  .do {{ background: var(--chart-2, #10b981); }}
  .card {{
    background: var(--card, #ffffff); color: var(--card-foreground, #171717);
    border: 1.5px solid var(--border, #e5e5e5); border-left: 4px solid var(--chart-3, #f59e0b);
    border-radius: var(--radius, 8px); padding: 11px 13px; display: flex; flex-direction: column; gap: 8px;
  }}
  .card-head {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; }}
  .card-title {{ font-size: 13.5px; font-weight: 700; }}
  .tag {{
    font-size: 10.5px; font-weight: 700; padding: 2px 7px; border-radius: 999px;
    background: color-mix(in srgb, var(--chart-2, #10b981) 14%, transparent);
    border: 1px solid color-mix(in srgb, var(--chart-2, #10b981) 40%, var(--border, #e5e5e5));
  }}
  .summary {{ font-size: 12.5px; color: var(--muted-foreground, #555); }}
  .choices {{ display: flex; flex-wrap: wrap; gap: 6px; }}
  .choice-btn {{
    border: 1px solid var(--border, #d4d4d8); background: var(--secondary, #f4f4f5);
    color: var(--secondary-foreground, #171717); padding: 6px 11px; border-radius: var(--radius, 6px);
    font-size: 12px; font-weight: 600; cursor: pointer;
  }}
  .choice-btn:hover {{ background: var(--accent, #e4e4e7); color: var(--accent-foreground, #171717); }}
  .choice-btn.selected {{ background: var(--primary, #2563eb); color: var(--primary-foreground, #ffffff); border-color: var(--primary, #2563eb); }}
  .rec {{ font-size: 10px; opacity: 0.85; }}
  details {{ margin-top: 2px; border-top: 1px dashed var(--border, #e5e5e5); padding-top: 6px; font-size: 11.5px; color: var(--muted-foreground, #666); }}
  summary {{ cursor: pointer; font-weight: 600; }}
  .detail-body {{ margin-top: 6px; font-family: var(--font-mono, ui-monospace, monospace); font-size: 11px; line-height: 1.55; }}
  .reply-box {{
    background: var(--muted, #f4f4f5); border: 1px solid var(--border, #e5e5e5);
    border-radius: var(--radius, 8px); padding: 9px 12px;
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
  }}
  .reply-label {{ font-size: 10.5px; font-weight: 700; color: var(--muted-foreground, #666); margin-bottom: 2px; }}
  .reply-text {{ font-size: 12.5px; font-weight: 600; }}
  .copy-btn {{
    border: 1px solid var(--border, #d4d4d8); background: var(--card, #ffffff); color: var(--foreground, #171717);
    padding: 5px 10px; border-radius: var(--radius, 6px); font-size: 11.5px; font-weight: 600; cursor: pointer; white-space: nowrap;
  }}
  .copy-btn:hover {{ background: var(--accent, #e4e4e7); color: var(--accent-foreground, #171717); }}
</style>
</head>
<body>
<div class="wrap">
  <div class="strip">
    <div class="strip-left">
      <span class="badge"><span class="dot dw"></span>判断待ち {len(decisions)}件</span>
      <span class="badge"><span class="dot dr"></span>稼働中 {running}件</span>
      <span class="badge"><span class="dot do"></span>確認待ち {ready}件</span>
    </div>
    <span style="color:var(--muted-foreground,#666);">{_esc(repo_label)}</span>
  </div>
{chr(10).join(cards_html)}
  <div class="reply-box">
    <div>
      <div class="reply-label">選んだ返答（コピーしてそのまま返す）</div>
      <div class="reply-text" id="reply-preview"></div>
    </div>
    <button class="copy-btn" id="copy-btn">コピー</button>
  </div>
</div>
<script>
const state = {defaults_json};
function update() {{
  document.getElementById("reply-preview").textContent = Object.values(state).join(" ");
}}
document.querySelectorAll(".choices").forEach(group => {{
  const key = group.dataset.group;
  group.querySelectorAll(".choice-btn").forEach(btn => {{
    btn.addEventListener("click", () => {{
      group.querySelectorAll(".choice-btn").forEach(b => b.classList.remove("selected"));
      btn.classList.add("selected");
      state[key] = btn.dataset.val;
      update();
    }});
  }});
}});
document.getElementById("copy-btn").addEventListener("click", async () => {{
  const txt = document.getElementById("reply-preview").textContent;
  try {{ await navigator.clipboard.writeText(txt); }} catch {{}}
  const b = document.getElementById("copy-btn");
  b.textContent = "コピー済み";
  setTimeout(() => b.textContent = "コピー", 1200);
}});
update();
</script>
</body>
</html>
"""


def main() -> int:
    p = argparse.ArgumentParser(
        prog="factory-card",
        description="Render Orca inline decision-card HTML",
        epilog='JSON schema: {"title": "...", "decisions": [{"title": "...", "tag": "...", "summary": ["..."], "choices": [{"label": "...", "reply": "...", "recommended": true}], "details": ["..."]}]}',
    )
    p.add_argument("--repo", default=None, help="Target repo path (used to read .factory/tasks.json counts)")
    p.add_argument("--input", default=None, help="JSON spec file (default: stdin)")
    p.add_argument("--out-dir", default=None, help="Output dir (default: $ORCA_CHAT_SCRATCH_DIR)")
    p.add_argument("--title", default=None, help="Override card title")
    args = p.parse_args()

    out_dir_str = args.out_dir or os.environ.get("ORCA_CHAT_SCRATCH_DIR", "").strip()
    if not out_dir_str:
        raise SystemExit("ORCA_CHAT_SCRATCH_DIR is not set and --out-dir was not provided.")

    raw = Path(args.input).read_text(encoding="utf-8") if args.input else sys.stdin.read()
    spec = json.loads(raw)
    if args.title:
        spec["title"] = args.title
    if args.repo and not spec.get("project"):
        spec["project"] = Path(args.repo).resolve().name

    counts = _load_task_counts(args.repo)
    html_text = render_html(spec, counts)

    out_dir = Path(out_dir_str)
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = f"decision-card-{uuid.uuid4().hex[:6]}.html"
    out_path = out_dir / fname
    out_path.write_text(html_text, encoding="utf-8")

    title_attr = (spec.get("title") or "判断待ち").replace('"', "'")
    print(json.dumps({
        "file": fname,
        "path": str(out_path),
        "directive": f'::orca-visual{{file="{fname}" title="{title_attr}"}}',
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
