"""Крок 0 — прийом. Читає вхідний файл і зводить колонки до канонічних імен."""
import os
import openpyxl


def carry_columns(source_cfg):
    """Оригінальні заголовки сирого файла, які лишаються в здачі як є."""
    raw = (source_cfg or {}).get("carry_columns") or []
    return [str(c) for c in raw if str(c).strip()]


def read_rows(path, source_cfg):
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    sheet = source_cfg.get("sheet", 0)
    ws = wb.worksheets[sheet] if isinstance(sheet, int) else wb[sheet]
    it = ws.iter_rows(values_only=True)
    hdr = list(next(it))
    pos = {h: i for i, h in enumerate(hdr) if h is not None}
    mapping = {k: v for k, v in (source_cfg.get("columns") or {}).items()
               if v and str(v) != "CHANGE_ME"}
    carry = carry_columns(source_cfg)
    missing = [src for src in list(mapping.values()) + carry if src not in pos]
    if missing:
        raise ValueError(f"У файлі немає колонок джерела: {missing}")
    dmap = source_cfg.get("direction_map", {})
    base = os.path.basename(path)
    out = []
    for n, r in enumerate(it, start=2):
        rec = {canon: r[pos[src]] for canon, src in mapping.items()}
        rec["direction"] = dmap.get(rec.get("direction"), rec.get("direction"))
        rec["_row_uid"] = f"{base}:{n}"
        rec["_source_file"] = base
        rec["_source_row"] = n
        for canon, src in (source_cfg.get("hint_columns") or {}).items():
            if src and src in pos:
                rec[f"_hint_{canon}"] = r[pos[src]]
        for name in carry:
            rec[name] = r[pos[name]]
        out.append(rec)
    wb.close()
    return out
