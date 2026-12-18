"""Diff bütçesinden bağımsız, yerel risk taraması."""

import re
from itertools import islice
from pathlib import PurePosixPath

from .diff import is_doc, is_test

MANIFESTS = {"package.json", "pyproject.toml", "setup.py", "pipfile", "go.mod",
             "cargo.toml", "pom.xml"}
AUTH = {"auth", "login", "session", "permission", "permissions", "security", "crypto", "password"}
PRIVATE_KEY = re.compile(r"-----BEGIN [^-\n]*PRIVATE KEY-----")
SECRET = re.compile(
    r"sk-ant-|sk-or-|ghp_|gho_|github_pat_|AKIA[0-9A-Z]{16}"
    r"""|(?i:api[_-]?key|secret|token|password)['"]?\s*[:=]\s*['"][^'"\n]{12}"""
)
CALL_HINT = re.compile(
    r"eval|exec|os\.system|pickle\.loads|yaml\.load|document\.write|Function|child_process"
    r"|dangerouslySetInnerHTML|subprocess|\.innerHTML"
)
# Yalın eval/exec yerleşikleri aranır; JS'teki `desen.exec(metin)` gibi yöntem çağrıları değil.
CALL = re.compile(
    r"(?<![.\w$])(?P<ad>eval|exec)\s*\("
    r"|\b(?P<ad2>os\.system|pickle\.loads|yaml\.load|document\.write|execute)\s*\("
    r"|\bnew\s+Function\s*\(|\b(?P<ad3>child_process|dangerouslySetInnerHTML|subprocess)\b"
    r"|\.innerHTML\s*=(?!=)"
)
SHELL = re.compile(r"\bshell\s*=\s*True\b")
LOADER = re.compile(r"\bLoader\s*=|,\s*(?:yaml\.)?\w*Loader\b")
F_STRING = re.compile(r"""\b[fF]['"]""")


def _has_secret(line):
    # Uzun difflerde tam ifadeyi yalnızca olası eşleşmelerde çalıştır.
    if "-----" in line and PRIVATE_KEY.search(line):
        return True
    if "sk-" in line or "gh" in line or "github_pat_" in line or "AKIA" in line:
        return SECRET.search(line)
    if len(line) >= 19 and ("=" in line or ":" in line):
        lower = line.lower()
        if "api" in lower or "secret" in lower or "token" in lower or "password" in lower:
            return SECRET.search(line)
    return False


def redact(text):
    lines = []
    private_key = False
    for line in text.split("\n"):
        if "-----" in line and PRIVATE_KEY.search(line):
            private_key = True
        if private_key or _has_secret(line):
            prefix = line[:1] if line.startswith(("+", "-", " ")) else ""
            lines.append(prefix + "[GİZLENDİ]")
        else:
            lines.append(line)
        if "-----END " in line and "PRIVATE KEY-----" in line:
            private_key = False
    return "\n".join(lines)


def _calls(line):
    if line.lstrip().startswith(("#", "//")):
        return
    seen = set()
    for match in CALL.finditer(line):
        name = (match["ad"] or match["ad2"] or match["ad3"]
                or ("new Function" if match[0].startswith("new") else ".innerHTML"))
        if name in seen:
            continue
        seen.add(name)
        if name == "subprocess" and not SHELL.search(line):
            continue
        if name == "yaml.load" and LOADER.search(line, match.end()):
            continue
        if name == "execute":
            args = line[match.end():]
            if "+" not in args and not ("{" in args and F_STRING.search(args)):
                continue
        yield name


def _signals(file):
    path = PurePosixPath(file.path.lower())
    name, dirs = path.name, path.parts[:-1]
    if (name in {"action.yml", "dockerfile", "makefile"} or name.endswith(".sh")
            or any(a == ".github" and b in {"workflows", "actions"} for a, b in zip(dirs, dirs[1:]))):
        yield "ci", "CI veya otomasyon betiği değişti; gizli bilgilere ve yetkilere erişebilir."
    if (name in MANIFESTS or name.startswith("build.gradle")
            or name.startswith("requirements") and name.endswith(".txt")):
        yield "bagimlilik", "Bağımlılık listesi değişti; yeni paketin kaynağını ve lisansını kontrol edin."
    if ((name.startswith(".env") and name not in {".env.example", ".env.sample"})
            or any("secret" in part or "credential" in part for part in path.parts)
            or name.endswith((".pem", ".key")) or name.startswith("id_rsa")):
        yield "gizli", "Gizli bilgi içerebilecek dosya değişti."
    if set(dirs) & {"migrations", "migrate", "alembic"} or name.endswith(".sql") or name == "schema.prisma":
        yield "veritabani", "Veritabanı şeması veya geçişi değişti; geri alma planı gerekir."
    if set(dirs) & AUTH or path.stem in AUTH:
        yield "yetki", "Kimlik doğrulama veya yetki kodu değişti."
    test = is_test(file.path)
    if (len(file.removed) >= 200 or file.new_path is None) and not test and not is_doc(file.path):
        yield "silme", f"Büyük silme: {len(file.removed)} satır."
    for number, line in file.added_lines.items():
        if len(line) < 4:
            continue
        if _has_secret(line):
            yield "anahtar", ("Gizli anahtar benzeri değer eklenmiş olabilir", number)
        if not test and CALL_HINT.search(line):
            for call in _calls(line):
                yield "cagri", (f"Eklenen satırda {call} kullanımı", number)


def _grouped(file):
    # Aynı dosyadaki aynı uyarı tek maddede toplanır: "(satır 3, 8, 21 ve 4 yer daha)".
    order, lines = [], {}
    for kind, reason in _signals(file):
        text, number = reason if isinstance(reason, tuple) else (reason, None)
        key = (kind, text)
        if key not in lines:
            order.append(key)
            lines[key] = []
        if number is not None:
            lines[key].append(number)
    for kind, text in order:
        numbers = lines[(kind, text)]
        if numbers:
            shown = ", ".join(map(str, numbers[:5]))
            extra = f" ve {len(numbers) - 5} yer daha" if len(numbers) > 5 else ""
            text = f"{text} (satır {shown}{extra})"
        yield kind, text


def risk_signals(files):
    signals = ({"dosya": file.path, "neden": reason, "tur": kind}
               for file in files for kind, reason in _grouped(file))
    return list(islice(signals, 20))
