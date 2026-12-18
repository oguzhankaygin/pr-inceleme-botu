"""Model yanıtını doğrulama ve Türkçe Markdown oluşturma."""

import html
import json
import re

from .llm import manual_prompt
from .risk import redact, risk_signals

MARKER = "<!-- pr-inceleme-botu -->"
PROMPT_BODY_LIMIT = 60_000
NOTE = "Bu otomatik bir incelemedir; onay ekip liderindedir."
BADGES = {"kritik": "🔴 Kritik", "onemli": "🟠 Önemli", "oneri": "🔵 Öneri"}


class ReviewError(Exception):
    pass


def _text(value, limit=1000):
    if not isinstance(value, str):
        return ""
    value = re.sub(r"[\ud800-\udfff]", "\ufffd", value)
    return " ".join(value.split())[:limit]


def _list(value, limit):
    if isinstance(value, str):
        value = [re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", line)
                 for line in value.splitlines()]
    if not isinstance(value, list):
        return []
    return [item for entry in value if (item := _text(entry))][:limit]


def validate(raw, files):
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", raw):
        try:
            data, _ = decoder.raw_decode(raw, match.start())
        except (ValueError, RecursionError):
            continue
        if isinstance(data, dict) and _text(data.get("ozet")):
            break
    else:
        raise ReviewError("Model yanıtında özet içeren geçerli bir inceleme JSON'u bulunamadı.")

    paths = {file.path: file.added for file in files}
    findings = []
    for item in data.get("bulgular") if isinstance(data.get("bulgular"), list) else []:
        if not isinstance(item, dict):
            continue
        level = item.get("onem")
        title = _text(item.get("baslik"), 160)
        explanation = _text(item.get("aciklama"))
        if not isinstance(level, str) or level not in BADGES or not title or not explanation:
            continue
        path = item.get("dosya")
        path = path if isinstance(path, str) and path in paths else None
        line = item.get("satir")
        if type(line) is not int or path is None or line not in paths[path]:
            line = None
        findings.append({"dosya": path, "satir": line, "onem": level,
                         "baslik": title, "aciklama": explanation,
                         "oneri": _text(item.get("oneri"))})
        if len(findings) == 15:
            break

    links = []
    for item in data.get("iliski") if isinstance(data.get("iliski"), list) else []:
        if not isinstance(item, dict):
            continue
        source, target = item.get("kaynak"), item.get("hedef")
        if (isinstance(source, str) and isinstance(target, str)
                and source in paths and target in paths and source != target
                and (source, target) not in links):
            links.append((source, target))
        if len(links) == 8:
            break
    return {"ozet": _text(data["ozet"]), "akis": _list(data.get("akis"), 6),
            "bulgular": findings, "sorular": _list(data.get("sorular"), 8),
            "test_onerileri": _list(data.get("test_onerileri"), 8), "iliski": links}


# Biçimlendirme, bağlantı ve otomatik bağlantı (":") üretebilen karakterler kaçırılır;
# nokta/virgül gibi zararsız noktalama okunabilirlik için olduğu gibi kalır.
MD_SPECIAL = set("\\`*_[]()#|!~:")


def _md(value):
    value = " ".join(value.split())
    # Model ve dosya adları Markdown/HTML, bağlantı veya mention oluşturamaz.
    return "".join(
        html.escape(char) if char in "<>&" else "&#64;" if char == "@"
        else "\\" + char if char in MD_SPECIAL else char
        for char in value
    )


def _finding(item, location=True):
    path, line = item["dosya"], item["satir"]
    place = _md(path) if path and location else ""
    if place and line is not None:
        place += f", satır {line}"
    result = f"**{BADGES[item['onem']]} · {_md(item['baslik'])}**"
    if place:
        result += f" ({place})"
    result += f"\n\n{_md(item['aciklama'])}"
    if item["oneri"]:
        result += f"\n\n**Öneri** {_md(item['oneri'])}"
    return result


def _diagram(links):
    if not links:
        return []
    nodes = dict.fromkeys(path for pair in links for path in pair)
    ids = {path: f"F{index}" for index, path in enumerate(nodes, 1)}
    lines = ["", "```mermaid", "flowchart LR"]
    for path, node in ids.items():
        # Mermaid kaynak koduna yalnızca güvenli etiket karakterleri ekle.
        label = "".join(char if char.isalnum() or char in " ./_-" else " "
                        for char in path[:100]).strip()
        lines.append(f'    {node}["{label or node}"]')
    lines.extend(f"    {ids[source]} --> {ids[target]}" for source, target in links)
    return [*lines, "```"]


def _skipped_lines(skipped):
    return [f"- {_md(path)} ({reason})" for path, reason in skipped]


def risk_section(risks):
    if not risks:
        return ""
    lines = ["## İnsan incelemesi gerekli", ""]
    for risk in risks:
        path = redact(risk["dosya"])
        # Aşırı uzun yollar diğer sinyalleri yorum bütçesinden çıkarmasın.
        if len(path) > 400:
            path = path[:199] + "…" + path[-200:]
        lines.append(f"- ⚠️ {_md(path)} — {risk['neden']}")
    return "\n".join(lines)


def render_prompt(files, skipped, title="", description="", *, nonce, risks=None):
    if risks is None:
        risks = risk_signals(files)
    intro = (
        "# Türkçe PR incelemesi — anahtarsız mod\n\n"
        "API anahtarı tanımlı olmadığı için otomatik inceleme yapılmadı. "
        "Aşağıdaki istemi kopyalayıp [ücretsiz Claude hesabınızda](https://claude.ai/new) "
        "yeni bir sohbete yapıştırın. Otomatik inceleme için depo ayarlarına "
        "`ANTHROPIC_API_KEY` veya `OPENROUTER_API_KEY` secret'ı ekleyin "
        "([README'deki maliyet bölümü](https://github.com/oguzhankaygin/pr-inceleme-botu"
        "#öğrenciler-için-maliyet), PR başına ≈0,002 $)."
    )
    if risks:
        intro += "\n\n" + risk_section(risks)
    skipped_heading = "\n\n## İncelenmeyen dosyalar\n\n"
    ending = f"\n\n{MARKER}"
    omitted = _skipped_lines(skipped)
    remaining = list(files)
    while remaining:
        prompt = manual_prompt("".join(file.patch for file in remaining), title, description,
                               nonce=nonce, risks=risks)
        fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", prompt)), default=0))
        details = (
            "<details><summary>Claude istemi (kopyala)</summary>\n\n"
            f"{fence}\n{prompt}\n{fence}\n\n</details>"
        )
        listing = skipped_heading + "\n".join(omitted) if omitted else ""
        body = f"{intro}\n\n{details}{listing}{ending}"
        if len(body) <= PROMPT_BODY_LIMIT:
            return body
        omitted.extend(_skipped_lines([(remaining.pop().path, "yorum bütçesini aşıyor")]))

    body = f"{intro}\n\nYorumda paylaşılabilecek bir diff dosyası bulunamadı."
    if omitted:
        body += skipped_heading
        room = PROMPT_BODY_LIMIT - len(body) - len(ending)
        listing = "\n".join(omitted)
        if len(listing) > room:
            note = "Diğer dosyalar yorum boyutu sınırı nedeniyle listelenemedi."
            room -= len(note) + 1
            for line in omitted:
                if len(line) + 1 > room:
                    break
                body += line + "\n"
                room -= len(line) + 1
            listing = note
        body += listing
    return body + ending


def _ordered(report):
    return sorted(report["bulgular"], key=lambda item: ("kritik", "onemli", "oneri").index(item["onem"]))


def render(report, skipped, include_inline=True, marker=False, *, risks=None, kucuk_oneriler=None):
    risks = report.get("risks") if risks is None else risks
    mode = kucuk_oneriler or report.get("kucuk_oneriler", "gizle")
    lines = ["# PR İnceleme Raporu", "", "## Özet", "", _md(report["ozet"])]
    if risks:
        lines.extend(["", risk_section(risks)])
    lines.extend(["", "## Değişikliğin akışı", ""])
    lines.extend([f"- {_md(item)}" for item in report["akis"]] or ["- Akış bilgisi yok."])
    lines.extend(_diagram(report["iliski"]))
    lines.extend(["", "## Bulgular", ""])
    findings, small = [], []
    for item in _ordered(report):
        if mode == "gizle" and item["onem"] == "oneri":
            small.append(_finding(item))
        elif include_inline or item["satir"] is None:
            findings.append(_finding(item))
    if findings:
        lines.append("\n\n".join(findings))
    elif len(report["bulgular"]) > len(small):
        lines.append("Satır bulguları diff üzerinde yer alıyor.")
    elif not small:
        lines.append("Bulgu yok.")
    if small:
        lines.extend(["", f"<details><summary>Küçük öneriler ({len(small)})</summary>",
                      "", "\n\n".join(small), "", "</details>"])
    for title, key in (("Sorular", "sorular"), ("Test önerileri", "test_onerileri")):
        lines.extend(["", f"## {title}", ""])
        lines.extend([f"- {_md(item)}" for item in report[key]] or ["- Yok."])
    if skipped:
        lines.extend(["", "## İncelenmeyen dosyalar", ""])
        lines.extend(_skipped_lines(skipped))
    footer = []
    if marker:
        footer.extend(["", MARKER])
    footer.extend(["", NOTE])
    if (cost := report.get("cost_usd")) is not None:
        footer.extend(["", f"_Tahmini model maliyeti · {cost:.6f} USD_"])
    ending = "\n".join(["", *footer, ""])
    body = "\n".join(lines)
    if len(body) + len(ending) > PROMPT_BODY_LIMIT:
        note = "\n\nRapor yorum boyutu sınırı nedeniyle kısaltıldı."
        close = "\n\n</details>"
        room = PROMPT_BODY_LIMIT - len(ending) - len(note) - len(close)
        body = body[:room].rsplit("\n", 1)[0]
        if body.rfind("<details>") > body.rfind("</details>"):
            body += close
        body += note
    return body + ending


def inline_comments(report, *, kucuk_oneriler=None):
    mode = kucuk_oneriler or report.get("kucuk_oneriler", "gizle")
    return [{"path": item["dosya"], "line": item["satir"], "side": "RIGHT",
             "body": _finding(item, location=False)}
            for item in _ordered(report) if item["satir"] is not None
            and (mode == "goster" or item["onem"] != "oneri")]
