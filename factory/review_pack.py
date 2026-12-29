"""Deterministic HTML viewer generator for UI review packages (`factory-git review-pack`).

Builds a self-contained, file://-ready `index.html` inside a temporary review directory
(e.g. `/tmp/factory/<repo>/<task>-review/`) from `manifest.json` (`sections` or flat `items`)
or auto-discovered media files.
"""

from __future__ import annotations

import html
import json
import sys
from pathlib import Path
from typing import Any, Optional

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
VIDEO_EXTS = frozenset({".mp4", ".webm", ".mov"})
RECOMMENDED_MAX_ITEMS = 10


def _safe_rel_path(base_dir: Path, raw_rel: str) -> str:
    rel = str(raw_rel or "").strip()
    if not rel:
        raise SystemExit("Review pack item is missing `src`.")
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        raise SystemExit(f"Review pack media path must be relative to the pack directory: {rel}")
    resolved = (base_dir / p).resolve()
    base_resolved = base_dir.resolve()
    if resolved != base_resolved and base_resolved not in resolved.parents:
        raise SystemExit(f"Review pack media path escapes the pack directory: {rel}")
    if not resolved.is_file():
        raise SystemExit(f"Review pack media file not found: {resolved}")
    return p.as_posix()


def _infer_kind(src: str, explicit: Optional[str]) -> str:
    if explicit in ("image", "video"):
        return explicit
    ext = Path(src).suffix.lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    raise SystemExit(f"Unsupported media file type for review pack: {src}")


def _mime_for_video(src: str) -> str:
    ext = Path(src).suffix.lower()
    if ext == ".mp4":
        return "video/mp4"
    if ext == ".webm":
        return "video/webm"
    if ext == ".mov":
        return "video/quicktime"
    return "video/mp4"


def _discover_items(pack_dir: Path) -> list[dict[str, Any]]:
    videos: list[Path] = []
    images: list[Path] = []
    for p in sorted(pack_dir.iterdir(), key=lambda x: x.name.lower()):
        if not p.is_file() or p.name.startswith("."):
            continue
        ext = p.suffix.lower()
        if ext in VIDEO_EXTS:
            videos.append(p)
        elif ext in IMAGE_EXTS:
            images.append(p)

    # Group same-stem mp4 + webm into one video item with fallbackSrc.
    video_by_stem: dict[str, list[Path]] = {}
    for vp in videos:
        video_by_stem.setdefault(vp.stem, []).append(vp)

    items: list[dict[str, Any]] = []
    for stem, group in sorted(video_by_stem.items()):
        ordered = sorted(group, key=lambda x: (0 if x.suffix.lower() == ".mp4" else 1, x.name))
        entry: dict[str, Any] = {
            "kind": "video",
            "title": stem.replace("-", " ").replace("_", " "),
            "src": ordered[0].name,
        }
        if len(ordered) > 1:
            entry["fallbackSrc"] = ordered[1].name
        items.append(entry)

    for ip in images:
        stem = ip.stem
        is_mobile = any(tok in stem.lower() for tok in ("mobile", "375", "390", "iphone", "narrow"))
        entry = {
            "kind": "image",
            "title": stem.replace("-", " ").replace("_", " "),
            "src": ip.name,
        }
        if is_mobile:
            entry["mobile"] = True
            entry["tag"] = "Mobile"
        items.append(entry)

    return items


def _normalize_preview_urls(raw: Any) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if not raw:
        return out
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return out
    for idx, entry in enumerate(raw):
        if isinstance(entry, str) and entry.strip():
            label = "実画面を開く" if len(raw) == 1 else f"実画面 {idx + 1}"
            out.append({"label": label, "url": entry.strip()})
        elif isinstance(entry, dict) and str(entry.get("url", "")).strip():
            out.append(
                {
                    "label": str(entry.get("label") or f"実画面 {idx + 1}").strip(),
                    "url": str(entry["url"]).strip(),
                }
            )
    return out


def _normalize_media_item(
    pack_dir: Path,
    item: Any,
    *,
    item_idx: int,
    label_prefix: str,
    section_number: Optional[int] = None,
    section_title: str = "",
) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise SystemExit(f"Review pack {label_prefix} must be a JSON object.")
    src = _safe_rel_path(pack_dir, str(item.get("src") or ""))
    kind = _infer_kind(src, item.get("kind"))
    check_point = str(item.get("checkPoint") or item.get("checkpoint") or "").strip()
    norm: dict[str, Any] = {
        "index": item_idx,
        "kind": kind,
        "title": str(item.get("title") or Path(src).stem).strip(),
        "tag": str(item.get("tag") or ("動画" if kind == "video" else "")).strip(),
        "checkPoint": check_point,
        "note": str(item.get("note") or "").strip(),
        "src": src,
        "mobile": bool(item.get("mobile", False)),
    }
    if section_number is not None:
        norm["sectionNumber"] = section_number
        norm["sectionTitle"] = section_title
    if kind == "video":
        norm["mime"] = _mime_for_video(src)
        fb = item.get("fallbackSrc")
        if fb:
            fb_safe = _safe_rel_path(pack_dir, str(fb))
            norm["fallbackSrc"] = fb_safe
            norm["fallbackMime"] = _mime_for_video(fb_safe)
    return norm


def _normalize_manifest(
    pack_dir: Path,
    raw: dict[str, Any],
    *,
    title_override: Optional[str] = None,
    summary_override: Optional[str] = None,
    pr_url_override: Optional[str] = None,
    preview_urls_override: Optional[list[str]] = None,
) -> dict[str, Any]:
    title = str(title_override or raw.get("title") or pack_dir.name).strip()
    summary = str(summary_override if summary_override is not None else raw.get("summary") or "").strip()
    pr_url = str(pr_url_override if pr_url_override is not None else raw.get("prUrl") or "").strip()

    previews = _normalize_preview_urls(raw.get("previewUrls"))
    if raw.get("previewUrl") and not previews:
        previews = _normalize_preview_urls([raw.get("previewUrl")])
    if preview_urls_override:
        for item in preview_urls_override:
            if "=" in item and not item.startswith(("http://", "https://", "file://")):
                lbl, url = item.split("=", 1)
                previews.append({"label": lbl.strip(), "url": url.strip()})
            else:
                previews.append({"label": "実画面を開く" if not previews else f"実画面 {len(previews) + 1}", "url": item.strip()})

    raw_errors = raw.get("errors") if isinstance(raw.get("errors"), dict) else {}
    console_err = raw_errors.get("console")
    http_err = raw_errors.get("http")
    err_note = str(raw_errors.get("note") or "").strip()
    errors: dict[str, Any] = {
        "console": int(console_err) if isinstance(console_err, int) else None,
        "http": int(http_err) if isinstance(http_err, int) else None,
        "note": err_note,
    }

    sections: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    media_items: list[dict[str, Any]] = []

    raw_sections = raw.get("sections")
    if raw_sections is not None:
        if not isinstance(raw_sections, list) or not raw_sections:
            raise SystemExit("`sections` in manifest.json must be a non-empty array.")
        media_counter = 0
        for s_idx, sec in enumerate(raw_sections, start=1):
            if not isinstance(sec, dict):
                raise SystemExit(f"Review pack section #{s_idx} must be a JSON object.")
            sec_title = str(sec.get("title") or "").strip()
            if not sec_title:
                raise SystemExit(f"Review pack section #{s_idx} is missing `title`.")
            raw_specs = sec.get("specs") or []
            if not isinstance(raw_specs, list):
                raise SystemExit(f"Review pack section #{s_idx} `specs` must be an array of strings.")
            specs = [str(s).strip() for s in raw_specs if str(s).strip()]
            empty_note = str(sec.get("emptyNote") or "画面変更なし（自動テストで確認済み）").strip()
            sec_raw_items = sec.get("items") or []
            if not isinstance(sec_raw_items, list):
                raise SystemExit(f"Review pack section #{s_idx} `items` must be an array.")

            sec_entry_indices: list[int] = []
            if sec_raw_items:
                for i_idx, raw_item in enumerate(sec_raw_items, start=1):
                    media_counter += 1
                    norm = _normalize_media_item(
                        pack_dir,
                        raw_item,
                        item_idx=media_counter,
                        label_prefix=f"section #{s_idx} item #{i_idx}",
                        section_number=s_idx,
                        section_title=sec_title,
                    )
                    sec_entry_indices.append(len(entries))
                    entries.append(norm)
                    media_items.append(norm)
            else:
                note_entry: dict[str, Any] = {
                    "index": 0,
                    "kind": "note",
                    "title": "画面変更なし",
                    "tag": "テスト確認",
                    "checkPoint": "",
                    "note": empty_note,
                    "mobile": False,
                    "sectionNumber": s_idx,
                    "sectionTitle": sec_title,
                }
                sec_entry_indices.append(len(entries))
                entries.append(note_entry)

            sections.append(
                {
                    "number": s_idx,
                    "title": sec_title,
                    "specs": specs,
                    "emptyNote": empty_note,
                    "entryIndices": sec_entry_indices,
                    "hasMedia": bool(sec_raw_items),
                }
            )
        if not media_items:
            raise SystemExit(f"No media items found across `sections` in {pack_dir}.")
    else:
        raw_items = raw.get("items")
        if raw_items is None:
            raw_items = _discover_items(pack_dir)
        if not isinstance(raw_items, list) or not raw_items:
            raise SystemExit(f"No media items found in {pack_dir} (add PNG/MP4/WebM files or `items`/`sections` in manifest.json).")
        for idx, item in enumerate(raw_items, start=1):
            norm = _normalize_media_item(
                pack_dir,
                item,
                item_idx=idx,
                label_prefix=f"item #{idx}",
            )
            entries.append(norm)
            media_items.append(norm)

    return {
        "title": title,
        "summary": summary,
        "prUrl": pr_url,
        "previewUrls": previews,
        "errors": errors,
        "sections": sections,
        "entries": entries,
        "items": media_items,
    }


def _safe_json_for_script(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False).replace("</", "<\\/")


def _render_html(data: dict[str, Any]) -> str:
    title_esc = html.escape(data["title"])
    summary_esc = html.escape(data["summary"])
    pr_url = data["prUrl"]
    previews = data["previewUrls"]
    errors = data["errors"]
    media_items = data["items"]

    err_pill_html = ""
    c_err = errors.get("console")
    h_err = errors.get("http")
    if c_err is not None or h_err is not None:
        total_err = (c_err or 0) + (h_err or 0)
        pill_cls = "pill-ok" if total_err == 0 else "pill-warn"
        parts = []
        if c_err is not None:
            parts.append(f"Console {c_err}")
        if h_err is not None:
            parts.append(f"HTTP {h_err}")
        label = "エラーなし (" + " / ".join(parts) + ")" if total_err == 0 else "エラー検出 (" + " / ".join(parts) + ")"
        title_attr = f' title="{html.escape(errors["note"])}"' if errors.get("note") else ""
        err_pill_html = f'<span class="pill {pill_cls}"{title_attr}>{html.escape(label)}</span>'

    has_pc = any(not x.get("mobile") for x in media_items)
    has_mobile = any(x.get("mobile") for x in media_items)
    viewport_filter_html = ""
    if has_pc and has_mobile:
        viewport_filter_html = (
            '<div class="seg" role="group" aria-label="画面幅フィルタ">'
            '<button type="button" id="flt-all" class="active">すべて</button>'
            '<button type="button" id="flt-pc">PC</button>'
            '<button type="button" id="flt-mobile">スマホ</button>'
            "</div>"
        )

    action_links: list[str] = []
    if pr_url:
        action_links.append(
            f'<a class="top-btn" href="{html.escape(pr_url)}" target="_blank" rel="noopener">PR</a>'
        )
    for idx, pv in enumerate(previews):
        cls = "top-btn top-btn-primary" if idx == 0 else "top-btn"
        action_links.append(
            f'<a class="{cls}" href="{html.escape(pv["url"])}" target="_blank" rel="noopener">{html.escape(pv["label"])}</a>'
        )
    actions_html = "".join(action_links)

    info_banner_html = ""
    if summary_esc or errors.get("note"):
        bits = []
        if summary_esc:
            bits.append(f"<span>{summary_esc}</span>")
        if errors.get("note"):
            bits.append(f'<span class="info-note">{html.escape(errors["note"])}</span>')
        info_banner_html = f'<div class="subbar">{" ".join(bits)}</div>'

    entries_json = _safe_json_for_script(data["entries"])
    sections_json = _safe_json_for_script(data["sections"])

    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{title_esc}</title>
  <style>
    :root {{
      --bg: #f4f5f7;
      --surface: #ffffff;
      --surface-2: #f8f9fb;
      --border: #dfe3ea;
      --text: #111827;
      --muted: #5b6472;
      --accent: #1d4ed8;
      --accent-soft: #eff6ff;
      --cp-bg: #f0f6ff;
      --cp-border: #bfdbfe;
      --cp-text: #1e3a8a;
      --ok-bg: #ecfdf3;
      --ok-text: #067647;
      --ok-border: #abefc6;
      --warn-bg: #fef3f2;
      --warn-text: #b42318;
      --warn-border: #fecdca;
      --topbar-h: 50px;
      --sans: -apple-system, BlinkMacSystemFont, "Hiragino Sans", "Hiragino Kaku Gothic ProN", "Noto Sans JP", sans-serif;
    }}
    * {{ box-sizing: border-box; }}
    html, body {{
      margin: 0;
      padding: 0;
      height: 100%;
      font-family: var(--sans);
      color: var(--text);
      background: var(--bg);
      -webkit-font-smoothing: antialiased;
    }}
    .app {{
      display: flex;
      flex-direction: column;
      height: 100vh;
    }}
    .topbar {{
      height: var(--topbar-h);
      min-height: var(--topbar-h);
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      padding: 0 16px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      z-index: 20;
    }}
    .topbar-left {{
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
    }}
    .topbar-title {{
      margin: 0;
      font-size: 15px;
      font-weight: 700;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    .pill {{
      display: inline-flex;
      align-items: center;
      font-size: 11px;
      font-weight: 600;
      padding: 2px 8px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--surface-2);
      color: var(--muted);
      white-space: nowrap;
    }}
    .pill-ok {{
      background: var(--ok-bg);
      color: var(--ok-text);
      border-color: var(--ok-border);
    }}
    .pill-warn {{
      background: var(--warn-bg);
      color: var(--warn-text);
      border-color: var(--warn-border);
    }}
    .topbar-right {{
      display: flex;
      align-items: center;
      gap: 8px;
      flex-shrink: 0;
    }}
    .seg {{
      display: inline-flex;
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 7px;
      padding: 2px;
    }}
    .seg button {{
      appearance: none;
      border: 0;
      background: transparent;
      color: var(--muted);
      font: inherit;
      font-size: 12px;
      font-weight: 600;
      padding: 4px 10px;
      border-radius: 5px;
      cursor: pointer;
    }}
    .seg button.active {{
      background: var(--surface);
      color: var(--text);
      box-shadow: 0 1px 2px rgba(0, 0, 0, 0.08);
    }}
    .top-btn {{
      display: inline-flex;
      align-items: center;
      text-decoration: none;
      font-size: 12px;
      font-weight: 600;
      padding: 6px 11px;
      border-radius: 7px;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text);
      white-space: nowrap;
    }}
    .top-btn:hover {{ background: var(--surface-2); }}
    .top-btn-primary {{
      background: var(--accent);
      border-color: var(--accent);
      color: #ffffff;
    }}
    .top-btn-primary:hover {{
      background: #1e40af;
      border-color: #1e40af;
    }}
    .subbar {{
      background: var(--surface-2);
      border-bottom: 1px solid var(--border);
      padding: 6px 16px;
      font-size: 12px;
      color: var(--muted);
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
      align-items: center;
    }}
    .info-note {{
      color: var(--text);
      opacity: 0.78;
    }}
    /* Master-Detail View */
    .stage-layout {{
      display: flex;
      flex: 1;
      min-height: 0;
      overflow: hidden;
    }}
    .sidebar {{
      width: 290px;
      min-width: 240px;
      background: var(--surface);
      border-right: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      min-height: 0;
    }}
    .item-list {{
      flex: 1;
      overflow-y: auto;
      padding: 8px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }}
    .nav-section-head {{
      font-size: 11px;
      font-weight: 700;
      color: var(--text);
      padding: 10px 8px 4px;
      line-height: 1.35;
      border-top: 1px solid var(--border);
      margin-top: 6px;
    }}
    .nav-section-head:first-child {{
      border-top: 0;
      margin-top: 0;
      padding-top: 4px;
    }}
    .nav-item {{
      appearance: none;
      width: 100%;
      text-align: left;
      background: transparent;
      border: 1px solid transparent;
      border-radius: 8px;
      padding: 8px 10px;
      cursor: pointer;
      color: var(--text);
      font: inherit;
      display: flex;
      flex-direction: column;
      gap: 3px;
    }}
    .nav-item:hover {{
      background: var(--surface-2);
    }}
    .nav-item.active {{
      background: var(--accent-soft);
      border-color: #bfdbfe;
    }}
    .nav-item.nav-note-only {{
      color: var(--muted);
    }}
    .nav-row {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
    }}
    .nav-title {{
      font-size: 13px;
      font-weight: 600;
      line-height: 1.35;
    }}
    .nav-num {{
      color: var(--muted);
      font-variant-numeric: tabular-nums;
      margin-right: 4px;
      font-weight: 500;
    }}
    .nav-tag {{
      font-size: 10px;
      font-weight: 600;
      padding: 1px 6px;
      border-radius: 999px;
      background: var(--surface-2);
      border: 1px solid var(--border);
      color: var(--muted);
      white-space: nowrap;
      flex-shrink: 0;
    }}
    .nav-tag-video {{
      background: #eef2ff;
      border-color: #c7d2fe;
      color: #3730a3;
    }}
    .nav-note {{
      font-size: 11px;
      color: var(--muted);
      line-height: 1.35;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
    }}
    .sidebar-foot {{
      padding: 8px 12px;
      border-top: 1px solid var(--border);
      font-size: 11px;
      color: var(--muted);
      background: var(--surface-2);
    }}
    .stage {{
      flex: 1;
      min-width: 0;
      display: flex;
      flex-direction: column;
      min-height: 0;
      background: #e9edf2;
    }}
    .section-panel {{
      display: none;
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      padding: 10px 16px;
      flex-shrink: 0;
    }}
    .section-panel.visible {{
      display: block;
    }}
    .section-panel-head {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
    }}
    .section-panel-title {{
      font-size: 13px;
      font-weight: 700;
      color: var(--text);
    }}
    .section-specs {{
      margin: 6px 0 0;
      padding-left: 18px;
      font-size: 12px;
      color: var(--muted);
      line-height: 1.5;
    }}
    .section-specs li {{
      margin: 1px 0;
    }}
    .stage-bar {{
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      padding: 8px 16px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-shrink: 0;
    }}
    .stage-meta {{
      min-width: 0;
      display: flex;
      align-items: baseline;
      gap: 10px;
      flex-wrap: wrap;
    }}
    .stage-title {{
      font-size: 14px;
      font-weight: 700;
    }}
    .stage-note {{
      font-size: 12px;
      color: var(--muted);
    }}
    .checkpoint-bar {{
      display: none;
      background: var(--cp-bg);
      border-bottom: 1px solid var(--cp-border);
      padding: 8px 16px;
      font-size: 13px;
      color: var(--cp-text);
      align-items: baseline;
      gap: 8px;
      flex-shrink: 0;
    }}
    .checkpoint-bar.visible {{
      display: flex;
    }}
    .cp-badge {{
      font-size: 11px;
      font-weight: 700;
      padding: 1px 7px;
      border-radius: 4px;
      background: #dbeafe;
      color: #1e40af;
      white-space: nowrap;
      flex-shrink: 0;
    }}
    .stage-controls {{
      display: flex;
      align-items: center;
      gap: 6px;
      flex-shrink: 0;
    }}
    .ctrl-btn {{
      appearance: none;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 4px 10px;
      font: inherit;
      font-size: 12px;
      font-weight: 600;
      color: var(--text);
      cursor: pointer;
    }}
    .ctrl-btn:hover {{ background: var(--surface-2); }}
    .ctrl-btn.active {{
      background: var(--accent-soft);
      border-color: #93c5fd;
      color: var(--accent);
    }}
    .stage-canvas {{
      flex: 1;
      min-height: 0;
      overflow: auto;
      padding: 16px;
      display: flex;
      align-items: center;
      justify-content: center;
    }}
    .stage-canvas.zoomed {{
      align-items: flex-start;
      justify-content: flex-start;
    }}
    .stage-canvas img {{
      max-width: 100%;
      max-height: 100%;
      width: auto;
      height: auto;
      display: block;
      border-radius: 8px;
      box-shadow: 0 4px 20px rgba(15, 23, 42, 0.12);
      border: 1px solid rgba(15, 23, 42, 0.08);
      background: #ffffff;
      cursor: zoom-in;
    }}
    .stage-canvas.zoomed img {{
      max-width: none;
      max-height: none;
      cursor: zoom-out;
      margin: 0 auto;
    }}
    .stage-canvas img.mobile-frame {{
      border: 6px solid #1f2937;
      border-radius: 22px;
    }}
    .stage-canvas video {{
      max-width: 100%;
      max-height: 100%;
      width: auto;
      height: auto;
      display: block;
      border-radius: 8px;
      background: #0f172a;
      box-shadow: 0 4px 20px rgba(15, 23, 42, 0.16);
    }}
    .note-card {{
      max-width: 640px;
      width: 100%;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 20px 24px;
      box-shadow: 0 2px 10px rgba(15, 23, 42, 0.06);
    }}
    .note-card h2 {{
      margin: 0 0 8px;
      font-size: 16px;
    }}
    .note-card p {{
      margin: 0 0 12px;
      font-size: 13px;
      color: var(--muted);
    }}
    .note-card ul {{
      margin: 0;
      padding-left: 18px;
      font-size: 13px;
      line-height: 1.6;
    }}
    /* Grid View */
    .grid-view {{
      display: none;
      flex: 1;
      overflow-y: auto;
      padding: 20px;
    }}
    .grid-container {{
      max-width: 1560px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 24px;
    }}
    .grid-sec-head {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px 16px;
      margin-bottom: 12px;
    }}
    .grid-sec-title {{
      margin: 0;
      font-size: 15px;
      font-weight: 700;
    }}
    .grid-wrap {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 18px;
    }}
    .grid-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow: hidden;
      cursor: pointer;
      display: flex;
      flex-direction: column;
      transition: border-color 0.15s ease, box-shadow 0.15s ease;
    }}
    .grid-card:hover {{
      border-color: #93c5fd;
      box-shadow: 0 4px 16px rgba(15, 23, 42, 0.08);
    }}
    .grid-head {{
      padding: 10px 14px;
      border-bottom: 1px solid var(--border);
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 8px;
    }}
    .grid-title {{
      font-size: 13px;
      font-weight: 700;
    }}
    .grid-cp {{
      padding: 8px 14px;
      font-size: 12px;
      background: var(--cp-bg);
      color: var(--cp-text);
      border-bottom: 1px solid var(--cp-border);
    }}
    .grid-note {{
      padding: 6px 14px 0;
      font-size: 12px;
      color: var(--muted);
    }}
    .grid-media {{
      background: #e9edf2;
      padding: 12px;
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 280px;
      flex: 1;
    }}
    .grid-media img, .grid-media video {{
      max-width: 100%;
      max-height: 460px;
      width: auto;
      height: auto;
      border-radius: 6px;
      display: block;
      box-shadow: 0 2px 8px rgba(15, 23, 42, 0.08);
    }}
    .app.mode-grid .stage-layout {{ display: none; }}
    .app.mode-grid .grid-view {{ display: block; }}
    @media (max-width: 900px) {{
      .stage-layout {{ flex-direction: column; }}
      .sidebar {{
        width: 100%;
        height: auto;
        border-right: 0;
        border-bottom: 1px solid var(--border);
      }}
      .item-list {{
        flex-direction: row;
        overflow-x: auto;
        overflow-y: hidden;
      }}
      .nav-section-head {{ display: none; }}
      .nav-item {{
        width: auto;
        min-width: 170px;
        flex-shrink: 0;
      }}
      .sidebar-foot {{ display: none; }}
      .grid-wrap {{ grid-template-columns: 1fr; }}
    }}
  </style>
</head>
<body>
  <div class="app" id="app">
    <header class="topbar">
      <div class="topbar-left">
        <h1 class="topbar-title">{title_esc}</h1>
        {err_pill_html}
      </div>
      <div class="topbar-right">
        {viewport_filter_html}
        <div class="seg" role="tablist" aria-label="表示切替">
          <button type="button" id="btn-stage" class="active" aria-selected="true">1枚表示</button>
          <button type="button" id="btn-grid" aria-selected="false">一覧表示</button>
        </div>
        {actions_html}
      </div>
    </header>
    {info_banner_html}
    <div class="stage-layout">
      <aside class="sidebar">
        <div class="item-list" id="item-list"></div>
        <div class="sidebar-foot">↑↓ / ←→ で切替・クリックまたは Z で原寸・G で一覧</div>
      </aside>
      <main class="stage">
        <div class="section-panel" id="section-panel">
          <div class="section-panel-head">
            <span class="section-panel-title" id="section-panel-title"></span>
          </div>
          <ul class="section-specs" id="section-specs"></ul>
        </div>
        <div class="stage-bar">
          <div class="stage-meta">
            <span class="stage-title" id="stage-title"></span>
            <span class="stage-note" id="stage-note"></span>
          </div>
          <div class="stage-controls">
            <button type="button" class="ctrl-btn" id="btn-zoom">原寸(100%)</button>
            <button type="button" class="ctrl-btn" id="btn-prev">前へ</button>
            <button type="button" class="ctrl-btn" id="btn-next">次へ</button>
          </div>
        </div>
        <div class="checkpoint-bar" id="checkpoint-bar">
          <span class="cp-badge">確認観点</span>
          <span id="checkpoint-text"></span>
        </div>
        <div class="stage-canvas" id="stage-canvas"></div>
      </main>
    </div>
    <section class="grid-view" id="grid-view">
      <div class="grid-container" id="grid-container"></div>
    </section>
  </div>
  <script>
    const ENTRIES = {entries_json};
    const SECTIONS = {sections_json};
    const SECTION_BY_NUM = Object.fromEntries(SECTIONS.map((s) => [s.number, s]));
    let viewportFilter = "all";
    let visibleIndices = ENTRIES.map((_, i) => i);
    let currentPos = 0;
    let zoomed = false;
    let mode = "stage";

    const app = document.getElementById("app");
    const listEl = document.getElementById("item-list");
    const secPanel = document.getElementById("section-panel");
    const secPanelTitle = document.getElementById("section-panel-title");
    const secSpecsEl = document.getElementById("section-specs");
    const titleEl = document.getElementById("stage-title");
    const noteEl = document.getElementById("stage-note");
    const cpBar = document.getElementById("checkpoint-bar");
    const cpText = document.getElementById("checkpoint-text");
    const canvasEl = document.getElementById("stage-canvas");
    const gridContainer = document.getElementById("grid-container");
    const btnStage = document.getElementById("btn-stage");
    const btnGrid = document.getElementById("btn-grid");
    const btnZoom = document.getElementById("btn-zoom");
    const btnPrev = document.getElementById("btn-prev");
    const btnNext = document.getElementById("btn-next");
    const fltAll = document.getElementById("flt-all");
    const fltPc = document.getElementById("flt-pc");
    const fltMobile = document.getElementById("flt-mobile");

    function matchesFilter(entry) {{
      if (entry.kind === "note") return true;
      if (viewportFilter === "pc") return !entry.mobile;
      if (viewportFilter === "mobile") return !!entry.mobile;
      return true;
    }}

    function recomputeVisible() {{
      const prevEntryIdx = visibleIndices[currentPos];
      visibleIndices = ENTRIES.map((_, i) => i).filter((i) => matchesFilter(ENTRIES[i]));
      const nextPos = visibleIndices.indexOf(prevEntryIdx);
      currentPos = nextPos >= 0 ? nextPos : 0;
    }}

    function setMode(nextMode) {{
      mode = nextMode;
      app.classList.toggle("mode-grid", mode === "grid");
      btnStage.classList.toggle("active", mode === "stage");
      btnGrid.classList.toggle("active", mode === "grid");
      btnStage.setAttribute("aria-selected", String(mode === "stage"));
      btnGrid.setAttribute("aria-selected", String(mode === "grid"));
    }}

    function setZoom(nextZoom) {{
      zoomed = nextZoom;
      canvasEl.classList.toggle("zoomed", zoomed);
      btnZoom.classList.toggle("active", zoomed);
      btnZoom.textContent = zoomed ? "画面に収める" : "原寸(100%)";
    }}

    function setViewportFilter(nextFilter) {{
      viewportFilter = nextFilter;
      if (fltAll) fltAll.classList.toggle("active", viewportFilter === "all");
      if (fltPc) fltPc.classList.toggle("active", viewportFilter === "pc");
      if (fltMobile) fltMobile.classList.toggle("active", viewportFilter === "mobile");
      recomputeVisible();
      renderSidebar();
      renderGrid();
      renderStage();
    }}

    function makeNavButton(entry, pos) {{
      const btn = document.createElement("button");
      btn.type = "button";
      btn.dataset.pos = String(pos);
      btn.className = "nav-item" + (entry.kind === "note" ? " nav-note-only" : "") + (pos === currentPos ? " active" : "");
      btn.onclick = () => selectPos(pos);
      const row = document.createElement("div");
      row.className = "nav-row";
      const t = document.createElement("span");
      t.className = "nav-title";
      if (entry.index > 0) {{
        const num = document.createElement("span");
        num.className = "nav-num";
        num.textContent = `${{entry.index}}.`;
        t.appendChild(num);
      }}
      t.appendChild(document.createTextNode(entry.title));
      row.appendChild(t);
      if (entry.tag) {{
        const tag = document.createElement("span");
        tag.className = "nav-tag" + (entry.kind === "video" ? " nav-tag-video" : "");
        tag.textContent = entry.tag;
        row.appendChild(tag);
      }}
      btn.appendChild(row);
      const sub = entry.checkPoint || entry.note;
      if (sub) {{
        const n = document.createElement("div");
        n.className = "nav-note";
        n.textContent = sub;
        btn.appendChild(n);
      }}
      return btn;
    }}

    function renderSidebar() {{
      listEl.innerHTML = "";
      if (SECTIONS.length > 0) {{
        const posByEntryIdx = new Map(visibleIndices.map((ei, pos) => [ei, pos]));
        SECTIONS.forEach((sec) => {{
          const secPositions = sec.entryIndices
            .map((ei) => posByEntryIdx.get(ei))
            .filter((p) => p !== undefined);
          if (secPositions.length === 0) return;
          const head = document.createElement("div");
          head.className = "nav-section-head";
          head.textContent = `${{sec.number}}. ${{sec.title}}`;
          listEl.appendChild(head);
          secPositions.forEach((pos) => {{
            listEl.appendChild(makeNavButton(ENTRIES[visibleIndices[pos]], pos));
          }});
        }});
      }} else {{
        visibleIndices.forEach((ei, pos) => {{
          listEl.appendChild(makeNavButton(ENTRIES[ei], pos));
        }});
      }}
    }}

    function renderStage() {{
      const entryIdx = visibleIndices[currentPos];
      const item = entryIdx !== undefined ? ENTRIES[entryIdx] : null;
      if (!item) {{
        secPanel.classList.remove("visible");
        cpBar.classList.remove("visible");
        titleEl.textContent = "";
        noteEl.textContent = "";
        canvasEl.innerHTML = "";
        return;
      }}

      const sec = item.sectionNumber ? SECTION_BY_NUM[item.sectionNumber] : null;
      if (sec) {{
        secPanel.classList.add("visible");
        secPanelTitle.textContent = `${{sec.number}}. ${{sec.title}}`;
        secSpecsEl.innerHTML = "";
        (sec.specs || []).forEach((sp) => {{
          const li = document.createElement("li");
          li.textContent = sp;
          secSpecsEl.appendChild(li);
        }});
        secSpecsEl.style.display = (sec.specs && sec.specs.length > 0) ? "" : "none";
      }} else {{
        secPanel.classList.remove("visible");
      }}

      const prefix = item.index > 0 ? `${{currentPos + 1}} / ${{visibleIndices.length}}  ` : "";
      titleEl.textContent = `${{prefix}}${{item.title}}`;
      noteEl.textContent = item.note || "";

      if (item.checkPoint) {{
        cpBar.classList.add("visible");
        cpText.textContent = item.checkPoint;
      }} else {{
        cpBar.classList.remove("visible");
        cpText.textContent = "";
      }}

      canvasEl.innerHTML = "";
      setZoom(false);

      if (item.kind === "note") {{
        btnZoom.style.display = "none";
        const card = document.createElement("div");
        card.className = "note-card";
        const h2 = document.createElement("h2");
        h2.textContent = sec ? `${{sec.number}}. ${{sec.title}}` : item.title;
        card.appendChild(h2);
        const p = document.createElement("p");
        p.textContent = item.note || "画面変更なし（自動テストで確認済み）";
        card.appendChild(p);
        if (sec && sec.specs && sec.specs.length > 0) {{
          const ul = document.createElement("ul");
          sec.specs.forEach((sp) => {{
            const li = document.createElement("li");
            li.textContent = sp;
            ul.appendChild(li);
          }});
          card.appendChild(ul);
        }}
        canvasEl.appendChild(card);
      }} else if (item.kind === "video") {{
        btnZoom.style.display = "none";
        const v = document.createElement("video");
        v.controls = true;
        v.muted = true;
        v.loop = true;
        v.playsInline = true;
        v.autoplay = true;
        const s1 = document.createElement("source");
        s1.src = item.src;
        s1.type = item.mime || "video/mp4";
        v.appendChild(s1);
        if (item.fallbackSrc) {{
          const s2 = document.createElement("source");
          s2.src = item.fallbackSrc;
          s2.type = item.fallbackMime || "video/webm";
          v.appendChild(s2);
        }}
        canvasEl.appendChild(v);
      }} else {{
        btnZoom.style.display = "";
        const img = document.createElement("img");
        img.src = item.src;
        img.alt = item.title;
        if (item.mobile) img.classList.add("mobile-frame");
        img.onclick = () => setZoom(!zoomed);
        canvasEl.appendChild(img);
      }}

      btnPrev.disabled = currentPos === 0;
      btnNext.disabled = currentPos >= visibleIndices.length - 1;
      const navButtons = listEl.querySelectorAll(".nav-item");
      navButtons.forEach((el) => {{
        const isActive = Number(el.dataset.pos) === currentPos;
        el.classList.toggle("active", isActive);
        if (isActive) el.scrollIntoView({{ block: "nearest" }});
      }});
    }}

    function makeGridCard(item, pos) {{
      const card = document.createElement("article");
      card.className = "grid-card";
      card.onclick = () => {{
        selectPos(pos);
        setMode("stage");
      }};
      const head = document.createElement("div");
      head.className = "grid-head";
      const t = document.createElement("span");
      t.className = "grid-title";
      t.textContent = item.index > 0 ? `${{item.index}}. ${{item.title}}` : item.title;
      head.appendChild(t);
      if (item.tag) {{
        const tag = document.createElement("span");
        tag.className = "nav-tag" + (item.kind === "video" ? " nav-tag-video" : "");
        tag.textContent = item.tag;
        head.appendChild(tag);
      }}
      card.appendChild(head);
      if (item.checkPoint) {{
        const cp = document.createElement("div");
        cp.className = "grid-cp";
        cp.textContent = `確認観点: ${{item.checkPoint}}`;
        card.appendChild(cp);
      }}
      if (item.note) {{
        const n = document.createElement("div");
        n.className = "grid-note";
        n.textContent = item.note;
        card.appendChild(n);
      }}
      if (item.kind !== "note") {{
        const media = document.createElement("div");
        media.className = "grid-media";
        if (item.kind === "video") {{
          const v = document.createElement("video");
          v.muted = true;
          v.loop = true;
          v.playsInline = true;
          v.controls = true;
          const s1 = document.createElement("source");
          s1.src = item.src;
          s1.type = item.mime || "video/mp4";
          v.appendChild(s1);
          if (item.fallbackSrc) {{
            const s2 = document.createElement("source");
            s2.src = item.fallbackSrc;
            s2.type = item.fallbackMime || "video/webm";
            v.appendChild(s2);
          }}
          media.appendChild(v);
        }} else {{
          const img = document.createElement("img");
          img.src = item.src;
          img.alt = item.title;
          img.loading = "lazy";
          media.appendChild(img);
        }}
        card.appendChild(media);
      }}
      return card;
    }}

    function renderGrid() {{
      gridContainer.innerHTML = "";
      if (SECTIONS.length > 0) {{
        const posByEntryIdx = new Map(visibleIndices.map((ei, pos) => [ei, pos]));
        SECTIONS.forEach((sec) => {{
          const secPositions = sec.entryIndices
            .map((ei) => posByEntryIdx.get(ei))
            .filter((p) => p !== undefined);
          if (secPositions.length === 0) return;
          const block = document.createElement("div");
          const head = document.createElement("div");
          head.className = "grid-sec-head";
          const h2 = document.createElement("h2");
          h2.className = "grid-sec-title";
          h2.textContent = `${{sec.number}}. ${{sec.title}}`;
          head.appendChild(h2);
          if (sec.specs && sec.specs.length > 0) {{
            const ul = document.createElement("ul");
            ul.className = "section-specs";
            sec.specs.forEach((sp) => {{
              const li = document.createElement("li");
              li.textContent = sp;
              ul.appendChild(li);
            }});
            head.appendChild(ul);
          }}
          block.appendChild(head);
          const wrap = document.createElement("div");
          wrap.className = "grid-wrap";
          secPositions.forEach((pos) => {{
            wrap.appendChild(makeGridCard(ENTRIES[visibleIndices[pos]], pos));
          }});
          block.appendChild(wrap);
          gridContainer.appendChild(block);
        }});
      }} else {{
        const wrap = document.createElement("div");
        wrap.className = "grid-wrap";
        visibleIndices.forEach((ei, pos) => {{
          wrap.appendChild(makeGridCard(ENTRIES[ei], pos));
        }});
        gridContainer.appendChild(wrap);
      }}
    }}

    function selectPos(pos) {{
      if (pos < 0 || pos >= visibleIndices.length) return;
      currentPos = pos;
      renderStage();
    }}

    btnStage.onclick = () => setMode("stage");
    btnGrid.onclick = () => setMode("grid");
    btnZoom.onclick = () => setZoom(!zoomed);
    btnPrev.onclick = () => selectPos(currentPos - 1);
    btnNext.onclick = () => selectPos(currentPos + 1);
    if (fltAll) fltAll.onclick = () => setViewportFilter("all");
    if (fltPc) fltPc.onclick = () => setViewportFilter("pc");
    if (fltMobile) fltMobile.onclick = () => setViewportFilter("mobile");

    document.addEventListener("keydown", (e) => {{
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "ArrowDown" || e.key === "ArrowRight" || e.key === "j") {{
        if (mode === "stage") {{ e.preventDefault(); selectPos(currentPos + 1); }}
      }} else if (e.key === "ArrowUp" || e.key === "ArrowLeft" || e.key === "k") {{
        if (mode === "stage") {{ e.preventDefault(); selectPos(currentPos - 1); }}
      }} else if (e.key === "g") {{
        e.preventDefault();
        setMode(mode === "stage" ? "grid" : "stage");
      }} else if (e.key === "z" && mode === "stage") {{
        const entry = ENTRIES[visibleIndices[currentPos]];
        if (entry && entry.kind === "image") {{
          e.preventDefault();
          setZoom(!zoomed);
        }}
      }}
    }});

    renderSidebar();
    renderGrid();
    renderStage();
  </script>
</body>
</html>
"""


def build_review_pack(
    directory: Path,
    *,
    manifest_path: Optional[Path] = None,
    title: Optional[str] = None,
    summary: Optional[str] = None,
    pr_url: Optional[str] = None,
    preview_urls: Optional[list[str]] = None,
) -> dict[str, Any]:
    pack_dir = Path(directory).expanduser().resolve()
    if not pack_dir.is_dir():
        raise SystemExit(f"Review pack directory not found: {pack_dir}")
    if (pack_dir / ".git").exists():
        raise SystemExit(f"Refusing to write review pack directly into a git repository root: {pack_dir}")

    mpath = Path(manifest_path).expanduser().resolve() if manifest_path else (pack_dir / "manifest.json")
    raw: dict[str, Any] = {}
    if manifest_path is not None:
        if not mpath.is_file():
            raise SystemExit(f"Manifest file not found: {mpath}")
        raw = json.loads(mpath.read_text(encoding="utf-8"))
    elif mpath.is_file():
        raw = json.loads(mpath.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SystemExit(f"Manifest must be a JSON object: {mpath}")

    data = _normalize_manifest(
        pack_dir,
        raw,
        title_override=title,
        summary_override=summary,
        pr_url_override=pr_url,
        preview_urls_override=preview_urls,
    )
    out_html = pack_dir / "index.html"
    out_html.write_text(_render_html(data), encoding="utf-8")

    item_count = len(data["items"])
    warning: Optional[str] = None
    if item_count > RECOMMENDED_MAX_ITEMS:
        warning = (
            f"Review pack has {item_count} media items (recommended <= 8, warn > {RECOMMENDED_MAX_ITEMS}). "
            "Focus on key human-judgment checkpoints and remove duplicate video frames or full mobile mirrors."
        )
        sys.stderr.write(f"[review-pack] {warning}\n")

    result: dict[str, Any] = {
        "ok": True,
        "html": str(out_html),
        "fileUrl": out_html.as_uri(),
        "title": data["title"],
        "sectionCount": len(data["sections"]),
        "itemCount": item_count,
        "videoCount": sum(1 for x in data["items"] if x["kind"] == "video"),
        "imageCount": sum(1 for x in data["items"] if x["kind"] == "image"),
    }
    if warning:
        result["warning"] = warning
    return result
