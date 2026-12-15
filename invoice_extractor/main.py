#!/usr/bin/env python3
"""
Extraction automatique de données de factures (JPG/JPEG/PNG) vers CSV
avec Claude Vision (API Anthropic).

Usage :
    python main.py                      # traitement complet
    python main.py --limit 5            # mode test : 5 premières factures
    python main.py --input ./mes_factures
    python main.py --retry-failed       # relance uniquement les factures en erreur
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import logging
import math
import os
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, ValidationError
from tqdm import tqdm

# --------------------------------------------------------------------------- #
# Constantes
# --------------------------------------------------------------------------- #

BASE_DIR = Path(__file__).resolve().parent

CSV_COLUMNS = ["nom_client", "numero_facture", "date_facture", "montant_ttc", "matricule_fiscal"]
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}

# Modèle utilisé si CLAUDE_MODEL est vide. À adapter dans le .env.
DEFAULT_MODEL = "claude-opus-5-5"

# Limites côté API pour les images (voir la documentation Vision d'Anthropic).
# Au-delà, Claude redimensionne lui-même l'image : on fait le même calcul en local
# pour ne pas envoyer de pixels inutiles, sans jamais descendre en dessous de ce
# que le modèle aurait réellement vu.
DEFAULT_MAX_LONG_EDGE = 2576          # bord long max (modèles « haute résolution »)
DEFAULT_MAX_VISUAL_TOKENS = 4784      # ceil(w/28) * ceil(h/28)
API_MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 Mo par image encodée
JPEG_QUALITY = 92

SYSTEM_PROMPT = (
    "Tu es un système spécialisé dans l’extraction de données comptables à partir "
    "de photographies de factures tunisiennes.\n\n"
    "Analyse attentivement l’image fournie et extrais exclusivement les cinq champs "
    "demandés : nom du client, numéro de facture, date de facture, montant total TTC "
    "et matricule fiscal du client.\n\n"
    "Accorde une attention particulière aux chiffres, aux lettres, aux séparateurs "
    "décimaux et aux zéros initiaux.\n\n"
    "Le matricule fiscal doit obligatoirement correspondre au client et non à "
    "l’entreprise émettrice.\n\n"
    "Le montant TTC doit obligatoirement correspondre au total final indiqué en bas "
    "de la facture.\n\n"
    "N’invente, ne complète et ne devine aucune information illisible.\n\n"
    "Si une information est absente ou illisible, retourne null pour ce champ.\n\n"
    "Retourne uniquement un objet JSON valide respectant le schéma demandé. Aucun "
    "commentaire, aucune explication et aucun texte supplémentaire."
)

USER_INSTRUCTIONS = """Extrais les cinq champs suivants de cette facture :

- nom_client : la valeur écrite devant « Client : ». Nom complet, tel qu'il apparaît.
- numero_facture : l'identifiant écrit devant « FACTURE N° ». Conserve lettres et chiffres.
- date_facture : la date principale de facturation, sous le numéro de facture, devant « Du : ».
  Ne pas confondre avec la date du bon de commande ou du bon de livraison.
  Format attendu : JJ/MM/AAAA.
- montant_ttc : uniquement le montant final écrit devant « Total T.T.C » en bas de la facture.
  Pas les montants TTC des lignes d'articles, ni le total HT, ni la TVA, ni le timbre fiscal, ni le FODEC.
  Montant en dinars tunisiens avec trois décimales, virgule comme séparateur décimal (ex. « 100,470 »).
- matricule_fiscal : la valeur écrite devant « M.F. » dans l'encadré du client en haut de la facture.
  Jamais le matricule fiscal de l'entreprise émettrice (pied de page).
  Recopie-le caractère par caractère, zéros initiaux, lettres et séparateurs compris.

La photo peut être inclinée, ombrée, mal éclairée ou prise sur un fond encombré :
concentre-toi sur la facture elle-même.
Si une valeur est absente ou illisible, mets null. Ne devine rien."""

# Schéma JSON pour les sorties structurées (output_config.format).
EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        name: {"anyOf": [{"type": "string"}, {"type": "null"}]} for name in CSV_COLUMNS
    },
    "required": list(CSV_COLUMNS),
    "additionalProperties": False,
}

log = logging.getLogger("invoice_extractor")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"Variable {name} invalide : « {raw} » (entier attendu)")


def _env_float(name: str) -> Optional[float]:
    raw = (os.getenv(name) or "").strip().replace(",", ".")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        raise SystemExit(f"Variable {name} invalide : « {raw} » (nombre attendu)")


@dataclass
class Config:
    input_dir: Path
    output_dir: Path
    checkpoint_dir: Path
    model: str
    max_workers: int = 3
    max_retries: int = 3
    max_tokens: int = 16000
    effort: Optional[str] = None
    structured_outputs: str = "auto"      # auto | on | off
    max_long_edge: int = DEFAULT_MAX_LONG_EDGE
    max_visual_tokens: int = DEFAULT_MAX_VISUAL_TOKENS
    requests_per_minute: int = 0          # 0 = pas de limite côté client
    price_input_per_mtok: Optional[float] = None
    price_output_per_mtok: Optional[float] = None

    @classmethod
    def from_env(cls, args: argparse.Namespace) -> "Config":
        load_dotenv(BASE_DIR / ".env")

        def resolve(p: str) -> Path:
            path = Path(p).expanduser()
            return path if path.is_absolute() else (Path.cwd() / path).resolve()

        model = (os.getenv("CLAUDE_MODEL") or "").strip() or DEFAULT_MODEL
        effort = (os.getenv("CLAUDE_EFFORT") or "").strip().lower() or None
        structured = (os.getenv("STRUCTURED_OUTPUTS") or "auto").strip().lower()
        if structured not in {"auto", "on", "off"}:
            raise SystemExit("STRUCTURED_OUTPUTS doit valoir auto, on ou off")

        cfg = cls(
            input_dir=resolve(args.input or os.getenv("INPUT_DIR") or "./factures"),
            output_dir=resolve(args.output or os.getenv("OUTPUT_DIR") or "./output"),
            checkpoint_dir=resolve(os.getenv("CHECKPOINT_DIR") or "./checkpoints"),
            model=model,
            max_workers=args.workers or _env_int("MAX_WORKERS", 3),
            max_retries=_env_int("MAX_RETRIES", 3),
            max_tokens=_env_int("MAX_TOKENS", 16000),
            effort=effort,
            structured_outputs=structured,
            max_long_edge=_env_int("MAX_IMAGE_LONG_EDGE", DEFAULT_MAX_LONG_EDGE),
            max_visual_tokens=_env_int("MAX_IMAGE_VISUAL_TOKENS", DEFAULT_MAX_VISUAL_TOKENS),
            requests_per_minute=_env_int("REQUESTS_PER_MINUTE", 0),
            price_input_per_mtok=_env_float("PRICE_INPUT_PER_MTOK"),
            price_output_per_mtok=_env_float("PRICE_OUTPUT_PER_MTOK"),
        )
        if cfg.max_workers < 1:
            raise SystemExit("MAX_WORKERS doit être >= 1")
        if cfg.max_retries < 1:
            raise SystemExit("MAX_RETRIES doit être >= 1")
        return cfg


# --------------------------------------------------------------------------- #
# Journalisation
# --------------------------------------------------------------------------- #

class TqdmHandler(logging.Handler):
    """Affiche les logs sans casser la barre de progression."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            tqdm.write(self.format(record), file=sys.stderr)
        except Exception:  # pragma: no cover
            self.handleError(record)


def setup_logging(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(threadName)s - %(message)s")

    fh = logging.FileHandler(output_dir / "processing.log", encoding="utf-8")
    fh.setFormatter(fmt)
    fh.setLevel(logging.INFO)
    log.addHandler(fh)

    ch = TqdmHandler()
    ch.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    ch.setLevel(logging.WARNING)
    log.addHandler(ch)

    # Les bibliothèques HTTP ne doivent jamais écrire d'en-têtes (clé API) dans nos logs.
    for noisy in ("anthropic", "httpx", "httpx2", "httpcore", "httpcore2"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# --------------------------------------------------------------------------- #
# Fichiers et images
# --------------------------------------------------------------------------- #

def natural_key(name: str) -> list[Any]:
    """Tri « naturel » : facture_2 avant facture_10."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def list_images(input_dir: Path) -> list[Path]:
    if not input_dir.is_dir():
        raise SystemExit(f"Dossier d'entrée introuvable : {input_dir}")
    files = [
        p for p in input_dir.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS and not p.name.startswith(".")
    ]
    return sorted(files, key=lambda p: natural_key(p.name))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def target_size(width: int, height: int, max_long_edge: int, max_visual_tokens: int) -> tuple[int, int]:
    """Taille finale : la plus grande taille (même ratio) qui respecte le bord long
    maximal et le budget de tokens visuels. Renvoie la taille d'origine si elle
    respecte déjà les deux limites (aucun redimensionnement inutile)."""

    def fits(w: int, h: int) -> bool:
        return max(w, h) <= max_long_edge and math.ceil(w / 28) * math.ceil(h / 28) <= max_visual_tokens

    if fits(width, height):
        return width, height
    scale = min(1.0, max_long_edge / max(width, height))
    scale = min(scale, math.sqrt(max_visual_tokens * 28 * 28 / (width * height)))
    w, h = max(1, int(width * scale)), max(1, int(height * scale))
    while not fits(w, h):  # ajustement fin à cause des arrondis par blocs de 28 px
        scale *= 0.99
        w, h = max(1, int(width * scale)), max(1, int(height * scale))
    return w, h


def prepare_image(path: Path, max_long_edge: int = DEFAULT_MAX_LONG_EDGE,
                  max_visual_tokens: int = DEFAULT_MAX_VISUAL_TOKENS) -> tuple[str, str, dict[str, Any]]:
    """Charge l'image en mémoire (le fichier original n'est jamais modifié),
    corrige l'orientation EXIF, convertit en RGB, redimensionne seulement si
    nécessaire et encode en Base64. Renvoie (media_type, base64, infos)."""
    with Image.open(path) as img:
        img.load()
        original_size = img.size
        img = ImageOps.exif_transpose(img)  # copie redressée
        if img.mode not in ("RGB", "L"):
            # Transparence éventuelle (PNG) aplatie sur fond blanc.
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGBA")
                bg = Image.new("RGB", img.size, (255, 255, 255))
                bg.paste(img, mask=img.getchannel("A"))
                img = bg
            else:
                img = img.convert("RGB")

        w, h = target_size(img.width, img.height, max_long_edge, max_visual_tokens)
        resized = (w, h) != img.size
        if resized:
            img = img.resize((w, h), Image.Resampling.LANCZOS)

        quality = JPEG_QUALITY
        while True:
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
            # Base64 augmente la taille de ~33 %.
            if len(data) * 4 / 3 <= API_MAX_IMAGE_BYTES or quality <= 60:
                break
            quality -= 8

        if len(data) * 4 / 3 > API_MAX_IMAGE_BYTES:
            raise ValueError("Image trop volumineuse même après compression")

    info = {
        "original_size": list(original_size),
        "sent_size": [img.width, img.height],
        "resized": resized,
        "jpeg_quality": quality,
    }
    return "image/jpeg", base64.standard_b64encode(data).decode("ascii"), info


# --------------------------------------------------------------------------- #
# Validation et normalisation
# --------------------------------------------------------------------------- #

class RawExtraction(BaseModel):
    """Structure brute renvoyée par Claude (toutes les valeurs en chaînes ou null)."""

    model_config = ConfigDict(extra="forbid")

    nom_client: Optional[str] = None
    numero_facture: Optional[str] = None
    date_facture: Optional[str] = None
    montant_ttc: Optional[str] = None
    matricule_fiscal: Optional[str] = None


_NULL_TOKENS = {"", "null", "none", "n/a", "na", "illisible", "-", "--"}


def clean_text(value: Any) -> Optional[str]:
    """Nettoyage minimal : espaces superflus. Aucune valeur n'est inventée."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    value = re.sub(r"\s+", " ", value.replace(" ", " ")).strip()
    if value.lower() in _NULL_TOKENS:
        return None
    return value


_DATE_PATTERNS = [
    re.compile(r"^(?P<d>\d{1,2})[/\-. ](?P<m>\d{1,2})[/\-. ](?P<y>\d{4}|\d{2})$"),
    re.compile(r"^(?P<y>\d{4})[/\-. ](?P<m>\d{1,2})[/\-. ](?P<d>\d{1,2})$"),
]


def normalize_date(value: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Renvoie (date JJ/MM/AAAA, motif d'erreur). Une date non reconnue est
    conservée telle quelle et signalée, jamais corrigée par supposition."""
    value = clean_text(value)
    if value is None:
        return None, None
    compact = re.sub(r"\s*([/\-.])\s*", r"\1", value)
    for pattern in _DATE_PATTERNS:
        m = pattern.match(compact)
        if not m:
            continue
        d, mo, y = int(m["d"]), int(m["m"]), m["y"]
        year = int(y) if len(y) == 4 else 2000 + int(y)
        try:
            parsed = date(year, mo, d)
        except ValueError:
            return value, f"date impossible : « {value} »"
        normalized = parsed.strftime("%d/%m/%Y")
        if not 2000 <= parsed.year <= date.today().year + 1:
            return normalized, f"année improbable : « {value} »"
        return normalized, None
    return value, f"format de date non reconnu : « {value} »"


def normalize_amount(value: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Normalise un montant en dinars tunisiens vers « 1234,567 ».

    - Le dernier séparateur (virgule ou point) suivi de chiffres est le séparateur décimal.
    - Les espaces, points ou virgules restants sont des séparateurs de milliers.
    - Le montant doit avoir exactement trois décimales ; sinon il est signalé.
    Renvoie (montant normalisé, motif de vérification)."""
    value = clean_text(value)
    if value is None:
        return None, None
    s = re.sub(r"(?i)(tnd|dtn|dt|dinars?|د\.?ت)\.?", "", value)
    s = s.replace(" ", "").replace("'", "").strip()
    if not re.fullmatch(r"[0-9.,]+", s) or not re.search(r"\d", s):
        return value, f"montant non numérique : « {value} »"

    seps = [c for c in s if c in ".,"]
    int_part, dec_part = s, ""
    if seps:
        last = max(s.rfind("."), s.rfind(","))
        if len(seps) > 1 and len(set(seps)) == 1 and len(s) - last - 1 == 3:
            # « 1.234.567 » : uniquement des séparateurs de milliers, pas de décimales.
            int_part, dec_part = s.replace(seps[0], ""), ""
        else:
            int_part, dec_part = s[:last], s[last + 1:]
            int_part = int_part.replace(".", "").replace(",", "")
    if not int_part:
        int_part = "0"
    if not int_part.isdigit() or (dec_part and not dec_part.isdigit()):
        return value, f"montant non numérique : « {value} »"

    try:
        amount = Decimal(f"{int(int_part)}.{dec_part or '0'}")
    except InvalidOperation:
        return value, f"montant non numérique : « {value} »"

    reason = None
    if len(dec_part) != 3:
        if len(dec_part) > 3:
            return value, f"plus de trois décimales : « {value} »"
        reason = f"le montant n'a pas trois décimales sur la facture : « {value} »"
    if amount <= 0:
        reason = f"montant nul ou négatif : « {value} »"

    formatted = f"{amount.quantize(Decimal('0.001')):f}".replace(".", ",")
    return formatted, reason


def normalize_invoice_number(value: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    value = clean_text(value)
    if value is None:
        return None, None
    value = re.sub(r"^(?i:facture\s*)?(?i:n°|n\.|no\.|num[ée]ro)\s*:?\s*", "", value).strip()
    compact = value.replace(" ", "")
    if not re.fullmatch(r"[A-Za-z0-9/\-_.]+", compact):
        return compact, f"numéro de facture inhabituel : « {value} »"
    if not re.search(r"\d", compact):
        return compact, f"numéro de facture sans chiffre : « {value} »"
    return compact, None


def normalize_tax_id(value: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Le matricule fiscal reste une chaîne : zéros initiaux, lettres et
    séparateurs sont conservés tels quels."""
    value = clean_text(value)
    if value is None:
        return None, None
    if not re.fullmatch(r"[A-Za-z0-9/\-. ]+", value):
        return value, f"matricule fiscal inhabituel : « {value} »"
    if not re.search(r"\d", value):
        return value, f"matricule fiscal sans chiffre : « {value} »"
    return value, None


def normalize_client(value: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    value = clean_text(value)
    if value is None:
        return None, None
    value = re.sub(r"^(?i:client)\s*:\s*", "", value).strip()
    if len(value) < 2:
        return value, f"nom du client trop court : « {value} »"
    return value, None


FIELD_LABELS = {
    "nom_client": "nom du client",
    "numero_facture": "numéro de facture",
    "date_facture": "date de facture",
    "montant_ttc": "montant TTC",
    "matricule_fiscal": "matricule fiscal",
}


def validate_extraction(raw: dict[str, Any]) -> tuple[dict[str, Optional[str]], list[str]]:
    """Valide et normalise les cinq champs. Renvoie (données, motifs de vérification)."""
    parsed = RawExtraction.model_validate(raw)
    normalizers = {
        "nom_client": normalize_client,
        "numero_facture": normalize_invoice_number,
        "date_facture": normalize_date,
        "montant_ttc": normalize_amount,
        "matricule_fiscal": normalize_tax_id,
    }
    data: dict[str, Optional[str]] = {}
    reasons: list[str] = []
    for name in CSV_COLUMNS:
        value, reason = normalizers[name](getattr(parsed, name))
        data[name] = value
        if value is None:
            reasons.append(f"champ absent ou illisible : {FIELD_LABELS[name]}")
        elif reason:
            reasons.append(reason)
    return data, reasons


def parse_model_json(text: str) -> dict[str, Any]:
    """Parse le JSON renvoyé par Claude (tolère un bloc ```json``` si les sorties
    structurées ne sont pas disponibles)."""
    text = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    if fence:
        text = fence.group(1)
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("la réponse n'est pas un objet JSON")
    return obj


def find_duplicates(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Regroupe les factures ayant le même numéro (comparaison insensible à la
    casse et aux espaces). Aucune ligne n'est supprimée."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        num = (row.get("data") or {}).get("numero_facture")
        if not num:
            continue
        key = re.sub(r"\s+", "", num).upper()
        groups.setdefault(key, []).append(row)
    return {k: v for k, v in groups.items() if len(v) > 1}


# --------------------------------------------------------------------------- #
# Checkpoint persistant
# --------------------------------------------------------------------------- #

class Checkpoint:
    """Checkpoint JSON indexé par empreinte SHA-256, sauvegardé de façon atomique
    après chaque facture."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.entries: dict[str, dict[str, Any]] = {}
        if path.exists():
            try:
                self.entries = json.loads(path.read_text(encoding="utf-8")).get("entries", {})
            except (json.JSONDecodeError, OSError) as exc:
                backup = path.with_suffix(f".corrompu-{int(time.time())}.json")
                path.replace(backup)
                log.error("Checkpoint illisible (%s), sauvegardé sous %s", exc, backup.name)

    def get(self, sha: str) -> Optional[dict[str, Any]]:
        return self.entries.get(sha)

    def record(self, sha: str, entry: dict[str, Any]) -> None:
        with self.lock:
            previous = self.entries.get(sha, {})
            entry["attempts_total"] = previous.get("attempts_total", 0) + entry.get("attempts", 0)
            self.entries[sha] = entry
            self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        payload = {"version": 1, "updated_at": now_iso(), "entries": self.entries}
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# Appel à Claude Vision
# --------------------------------------------------------------------------- #

class PermanentError(Exception):
    """Erreur qui ne disparaîtra pas en réessayant (refus, requête invalide...)."""


class TemporaryError(Exception):
    """Erreur passagère : on réessaie avec backoff exponentiel."""

    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


class RateLimiter:
    """Pause partagée entre workers après un 429 + débit maximal optionnel."""

    def __init__(self, requests_per_minute: int = 0):
        self.lock = threading.Lock()
        self.pause_until = 0.0
        self.min_interval = 60.0 / requests_per_minute if requests_per_minute > 0 else 0.0
        self.next_slot = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            start = max(now, self.pause_until, self.next_slot)
            self.next_slot = start + self.min_interval
        delay = start - time.monotonic()
        if delay > 0:
            time.sleep(delay)

    def pause(self, seconds: float) -> None:
        with self.lock:
            self.pause_until = max(self.pause_until, time.monotonic() + seconds)


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    def add(self, other: "Usage") -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_input_tokens += other.cache_read_input_tokens
        self.cache_creation_input_tokens += other.cache_creation_input_tokens


def _usage_from_response(resp: Any) -> Usage:
    u = getattr(resp, "usage", None)
    if u is None:
        return Usage()
    return Usage(
        input_tokens=getattr(u, "input_tokens", 0) or 0,
        output_tokens=getattr(u, "output_tokens", 0) or 0,
        cache_read_input_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
        cache_creation_input_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
    )


def _retry_after_seconds(exc: Exception) -> Optional[float]:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    raw = headers.get("retry-after")
    try:
        return float(raw) if raw is not None else None
    except ValueError:
        return None


class ClaudeExtractor:
    def __init__(self, cfg: Config, client: Any = None):
        self.cfg = cfg
        if client is None:
            import anthropic

            # On gère nous-mêmes les tentatives (3 max) et le backoff.
            client = anthropic.Anthropic(max_retries=0, timeout=300.0)
        self.client = client
        self.rate_limiter = RateLimiter(cfg.requests_per_minute)
        self.use_structured = cfg.structured_outputs != "off"
        self._structured_lock = threading.Lock()

    # -- requête ----------------------------------------------------------- #
    def _build_request(self, media_type: str, b64: str) -> dict[str, Any]:
        output_config: dict[str, Any] = {}
        if self.use_structured:
            output_config["format"] = {"type": "json_schema", "schema": EXTRACTION_SCHEMA}
        if self.cfg.effort:
            output_config["effort"] = self.cfg.effort
        request: dict[str, Any] = {
            "model": self.cfg.model,
            "max_tokens": self.cfg.max_tokens,
            "system": SYSTEM_PROMPT,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}},
                    {"type": "text", "text": USER_INSTRUCTIONS},
                ],
            }],
        }
        if output_config:
            request["output_config"] = output_config
        return request

    def _call_api(self, media_type: str, b64: str) -> Any:
        import anthropic

        self.rate_limiter.wait()
        try:
            return self.client.messages.create(**self._build_request(media_type, b64))
        except anthropic.BadRequestError as exc:
            msg = str(exc).lower()
            if (self.use_structured and self.cfg.structured_outputs == "auto"
                    and any(k in msg for k in ("output_config", "json_schema", "structured output"))):
                with self._structured_lock:
                    if self.use_structured:
                        self.use_structured = False
                        log.warning("Sorties structurées non prises en charge par %s : "
                                    "bascule sur la validation JSON stricte.", self.cfg.model)
                return self._call_api(media_type, b64)
            raise PermanentError(f"requête refusée par l'API (400) : {exc}") from exc
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.NotFoundError) as exc:
            # Erreur de configuration (clé, modèle) : inutile de continuer le lot.
            raise
        except anthropic.RateLimitError as exc:
            retry_after = _retry_after_seconds(exc)
            self.rate_limiter.pause(retry_after or 10.0)
            raise TemporaryError(f"limite de débit atteinte (429)", retry_after) from exc
        except anthropic.APIStatusError as exc:
            if exc.status_code in (408, 409) or exc.status_code >= 500:
                raise TemporaryError(f"erreur serveur ({exc.status_code})", _retry_after_seconds(exc)) from exc
            raise PermanentError(f"erreur API ({exc.status_code}) : {exc}") from exc
        except anthropic.APIConnectionError as exc:  # inclut APITimeoutError
            raise TemporaryError(f"erreur réseau : {exc.__class__.__name__}") from exc

    def extract(self, media_type: str, b64: str) -> tuple[dict[str, Any], Usage, int]:
        """Renvoie (JSON brut, consommation de tokens, nombre de tentatives)."""
        usage = Usage()
        last_error: Optional[Exception] = None
        for attempt in range(1, self.cfg.max_retries + 1):
            try:
                resp = self._call_api(media_type, b64)
                usage.add(_usage_from_response(resp))
                stop = getattr(resp, "stop_reason", None)
                if stop == "refusal":
                    raise PermanentError("le modèle a refusé de traiter l'image")
                if stop == "max_tokens":
                    raise TemporaryError("réponse tronquée (max_tokens atteint)")
                text = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")
                if not text.strip():
                    raise TemporaryError("réponse vide")
                try:
                    raw = parse_model_json(text)
                    RawExtraction.model_validate(raw)
                except (json.JSONDecodeError, ValueError, ValidationError) as exc:
                    raise TemporaryError(f"JSON invalide : {exc}") from exc
                return raw, usage, attempt
            except TemporaryError as exc:
                last_error = exc
                if attempt >= self.cfg.max_retries:
                    break
                delay = exc.retry_after or min(60.0, 2 ** attempt) + random.uniform(0, 1)
                log.warning("Tentative %d/%d échouée (%s), nouvel essai dans %.1fs",
                            attempt, self.cfg.max_retries, exc, delay)
                time.sleep(delay)
            except PermanentError as exc:
                exc.usage = usage  # type: ignore[attr-defined]
                exc.attempts = attempt  # type: ignore[attr-defined]
                raise
        err = PermanentError(f"échec après {self.cfg.max_retries} tentatives : {last_error}")
        err.usage = usage  # type: ignore[attr-defined]
        err.attempts = self.cfg.max_retries  # type: ignore[attr-defined]
        raise err


# --------------------------------------------------------------------------- #
# Traitement d'une facture
# --------------------------------------------------------------------------- #

def process_invoice(path: Path, sha: str, extractor: ClaudeExtractor, cfg: Config) -> dict[str, Any]:
    started = time.monotonic()
    entry: dict[str, Any] = {
        "file": path.name,
        "sha256": sha,
        "model": cfg.model,
        "processed_at": now_iso(),
        "data": None,
        "raw": None,
        "review_reasons": [],
        "error": None,
        "attempts": 0,
        "usage": asdict_usage(Usage()),
    }
    try:
        media_type, b64, info = prepare_image(path, cfg.max_long_edge, cfg.max_visual_tokens)
        entry["image"] = info
        raw, usage, attempts = extractor.extract(media_type, b64)
        data, reasons = validate_extraction(raw)
        entry.update(status="success", raw=raw, data=data, review_reasons=reasons,
                     attempts=attempts, usage=asdict_usage(usage))
    except PermanentError as exc:
        entry.update(status="error", error=str(exc), attempts=getattr(exc, "attempts", 0),
                     usage=asdict_usage(getattr(exc, "usage", Usage())))
    except Exception as exc:  # image corrompue, etc. : on n'arrête pas le lot
        import anthropic

        if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError,
                            anthropic.NotFoundError)):
            raise
        entry.update(status="error", error=f"{exc.__class__.__name__} : {exc}")
    entry["duration_s"] = round(time.monotonic() - started, 2)
    return entry


def asdict_usage(u: Usage) -> dict[str, int]:
    return {
        "input_tokens": u.input_tokens,
        "output_tokens": u.output_tokens,
        "cache_read_input_tokens": u.cache_read_input_tokens,
        "cache_creation_input_tokens": u.cache_creation_input_tokens,
    }


# --------------------------------------------------------------------------- #
# Fichiers de sortie
# --------------------------------------------------------------------------- #

def _write_csv(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter=";", quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
        writer.writerow(header)
        for row in rows:
            writer.writerow(["" if v is None else str(v) for v in row])
    os.replace(tmp, path)


def write_outputs(results: list[dict[str, Any]], cfg: Config, run_stats: dict[str, Any]) -> dict[str, Any]:
    """Écrit les CSV et le rapport à partir de l'état du checkpoint.
    `results` est trié dans l'ordre déterministe des fichiers."""
    out = cfg.output_dir
    out.mkdir(parents=True, exist_ok=True)

    successes = [r for r in results if r.get("status") == "success"]
    errors = [r for r in results if r.get("status") == "error"]

    # Doublons (numéro de facture identique) et images identiques (même SHA-256).
    duplicates = find_duplicates(successes)
    dup_files: dict[str, str] = {}
    for num, group in duplicates.items():
        for r in group:
            others = ", ".join(o["file"] for o in group if o is not r)
            dup_files[r["file"]] = f"numéro de facture en double ({num}) avec : {others}"
    by_sha: dict[str, list[str]] = {}
    for r in results:
        by_sha.setdefault(r["sha256"], []).append(r["file"])

    # 1. factures.csv : exactement les cinq colonnes, une ligne par facture extraite.
    _write_csv(out / "factures.csv", CSV_COLUMNS,
               [[r["data"].get(c) for c in CSV_COLUMNS] for r in successes])

    # 2. factures_a_verifier.csv
    review_rows = []
    for r in successes:
        reasons = list(r.get("review_reasons") or [])
        if r["file"] in dup_files:
            reasons.append(dup_files[r["file"]])
        same_image = [f for f in by_sha[r["sha256"]] if f != r["file"]]
        if same_image:
            reasons.append("image identique à : " + ", ".join(same_image))
        if reasons:
            review_rows.append([r["file"], *[r["data"].get(c) for c in CSV_COLUMNS], " | ".join(reasons)])
    _write_csv(out / "factures_a_verifier.csv", ["fichier", *CSV_COLUMNS, "motifs"], review_rows)

    # 3. doublons.csv
    dup_rows = []
    for num in sorted(duplicates, key=natural_key):
        for r in duplicates[num]:
            dup_rows.append([num, r["file"], *[r["data"].get(c) for c in CSV_COLUMNS]])
    _write_csv(out / "doublons.csv", ["numero_en_double", "fichier", *CSV_COLUMNS], dup_rows)

    # 4. erreurs.csv
    _write_csv(out / "erreurs.csv", ["fichier", "sha256", "tentatives", "erreur", "horodatage"],
               [[r["file"], r["sha256"], r.get("attempts_total", r.get("attempts", 0)),
                 r.get("error"), r.get("processed_at")] for r in errors])

    # 5. rapport.json
    total_usage = Usage()
    for r in results:
        u = r.get("usage") or {}
        total_usage.add(Usage(**{k: u.get(k, 0) for k in asdict_usage(Usage())}))
    cost = estimate_cost(total_usage, cfg)
    report = {
        "genere_le": now_iso(),
        "modele": cfg.model,
        "dossier_entree": str(cfg.input_dir),
        "statistiques": {
            "factures_trouvees": run_stats["total_files"],
            "factures_traitees": len(successes) + len(errors),
            "factures_restantes": run_stats["total_files"] - len(successes) - len(errors),
            "reussites": len(successes),
            "erreurs": len(errors),
            "a_verifier": len(review_rows),
            "numeros_en_double": len(duplicates),
        },
        "tokens_cumules": asdict_usage(total_usage),
        "cout_estime_usd_cumule": cost,
        "derniere_execution": run_stats,
        "correspondance": [
            {
                "fichier": r["file"],
                "sha256": r["sha256"],
                "statut": r.get("status"),
                "donnees": r.get("data"),
                "valeurs_brutes": r.get("raw"),
                "motifs_verification": r.get("review_reasons") or [],
                "erreur": r.get("error"),
                "tentatives": r.get("attempts_total", r.get("attempts", 0)),
                "tokens": r.get("usage"),
                "image": r.get("image"),
                "traite_le": r.get("processed_at"),
            }
            for r in results
        ],
    }
    tmp = out / "rapport.json.tmp"
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, out / "rapport.json")
    return report


def estimate_cost(usage: Usage, cfg: Config) -> Optional[float]:
    if cfg.price_input_per_mtok is None or cfg.price_output_per_mtok is None:
        return None
    # Tarifs indicatifs : lectures de cache à 0,1x et écritures à 1,25x le prix d'entrée.
    inp = (usage.input_tokens
           + usage.cache_read_input_tokens * 0.1
           + usage.cache_creation_input_tokens * 1.25) * cfg.price_input_per_mtok
    out = usage.output_tokens * cfg.price_output_per_mtok
    return round((inp + out) / 1_000_000, 4)


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #

def run(cfg: Config, limit: Optional[int] = None, retry_failed: bool = False,
        client: Any = None) -> dict[str, Any]:
    started = time.monotonic()
    files = list_images(cfg.input_dir)
    checkpoint = Checkpoint(cfg.checkpoint_dir / "checkpoint.json")

    log.info("=== Démarrage : %d image(s) dans %s, modèle %s, %d worker(s) ===",
             len(files), cfg.input_dir, cfg.model, cfg.max_workers)

    hashes = {p: sha256_file(p) for p in files}

    todo: list[Path] = []
    skipped_errors = 0
    seen_in_run: set[str] = set()
    for p in files:
        entry = checkpoint.get(hashes[p])
        status = entry.get("status") if entry else None
        if hashes[p] in seen_in_run:
            continue  # même image en double : un seul appel API
        if retry_failed:
            if status == "error":
                todo.append(p)
                seen_in_run.add(hashes[p])
        elif status is None:
            todo.append(p)
            seen_in_run.add(hashes[p])
        elif status == "error":
            skipped_errors += 1

    if limit is not None:
        todo = todo[:limit]

    if skipped_errors and not retry_failed:
        log.warning("%d facture(s) en erreur ignorée(s). Relancez avec --retry-failed.", skipped_errors)
    already_done = sum(1 for p in files if (checkpoint.get(hashes[p]) or {}).get("status") == "success")
    log.info("Déjà extraites : %d | À traiter maintenant : %d", already_done, len(todo))

    run_usage = Usage()
    ok = ko = 0
    if todo:
        extractor = ClaudeExtractor(cfg, client=client)
        with ThreadPoolExecutor(max_workers=cfg.max_workers, thread_name_prefix="worker") as pool, \
                tqdm(total=len(todo), unit="facture", desc="Extraction") as bar:
            futures = {pool.submit(process_invoice, p, hashes[p], extractor, cfg): p for p in todo}
            try:
                for fut in as_completed(futures):
                    p = futures[fut]
                    entry = fut.result()
                    checkpoint.record(hashes[p], entry)
                    u = entry.get("usage") or {}
                    run_usage.add(Usage(**u))
                    if entry["status"] == "success":
                        ok += 1
                        if entry["review_reasons"]:
                            log.info("%s : extrait, à vérifier (%s)", p.name, " | ".join(entry["review_reasons"]))
                        else:
                            log.info("%s : extrait", p.name)
                    else:
                        ko += 1
                        log.error("%s : ÉCHEC - %s", p.name, entry["error"])
                    bar.update(1)
                    bar.set_postfix(ok=ok, erreurs=ko, tok_in=run_usage.input_tokens,
                                    tok_out=run_usage.output_tokens)
            except BaseException:
                for f in futures:
                    f.cancel()
                raise

    # Résultats pour tous les fichiers présents dans le dossier (ordre déterministe).
    results = []
    for p in files:
        entry = checkpoint.get(hashes[p])
        if entry:
            results.append({**entry, "file": p.name})

    duration = round(time.monotonic() - started, 1)
    run_stats = {
        "total_files": len(files),
        "traitees_cette_execution": ok + ko,
        "reussites_cette_execution": ok,
        "erreurs_cette_execution": ko,
        "tokens_entree_cette_execution": run_usage.input_tokens,
        "tokens_sortie_cette_execution": run_usage.output_tokens,
        "cout_estime_usd_cette_execution": estimate_cost(run_usage, cfg),
        "duree_secondes": duration,
        "mode": "retry-failed" if retry_failed else ("test" if limit is not None else "complet"),
    }
    report = write_outputs(results, cfg, run_stats)
    print_summary(report, run_stats, cfg)
    return report


def print_summary(report: dict[str, Any], run_stats: dict[str, Any], cfg: Config) -> None:
    s = report["statistiques"]
    cost = run_stats["cout_estime_usd_cette_execution"]
    lines = [
        "",
        "================ Résumé ================",
        f"Factures trouvées        : {s['factures_trouvees']}",
        f"Traitées (cumul)         : {s['factures_traitees']}",
        f"Restantes                : {s['factures_restantes']}",
        f"Réussites (cumul)        : {s['reussites']}",
        f"Erreurs (cumul)          : {s['erreurs']}",
        f"À vérifier               : {s['a_verifier']}",
        f"Numéros en double        : {s['numeros_en_double']}",
        f"Cette exécution          : {run_stats['traitees_cette_execution']} traitée(s), "
        f"{run_stats['reussites_cette_execution']} OK, {run_stats['erreurs_cette_execution']} erreur(s)",
        f"Tokens entrée / sortie   : {run_stats['tokens_entree_cette_execution']} / "
        f"{run_stats['tokens_sortie_cette_execution']}",
        f"Coût estimé              : {f'{cost:.4f} USD' if cost is not None else 'tarifs non renseignés'}",
        f"Durée                    : {run_stats['duree_secondes']} s",
        f"Résultats                : {cfg.output_dir}",
        "========================================",
    ]
    text = "\n".join(lines)
    print(text)
    log.info(text)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Extraction de factures JPG/PNG vers CSV avec Claude Vision")
    parser.add_argument("--input", help="dossier des images (par défaut INPUT_DIR ou ./factures)")
    parser.add_argument("--output", help="dossier de sortie (par défaut OUTPUT_DIR ou ./output)")
    parser.add_argument("--limit", type=int, help="mode test : traiter seulement les N premières factures")
    parser.add_argument("--retry-failed", action="store_true", help="relancer uniquement les factures en erreur")
    parser.add_argument("--workers", type=int, help="nombre de workers parallèles (par défaut MAX_WORKERS ou 3)")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit doit être >= 1")
    cfg = Config.from_env(args)
    setup_logging(cfg.output_dir)

    if not (os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN") or os.getenv("ANTHROPIC_PROFILE")):
        log.warning("ANTHROPIC_API_KEY n'est pas défini : le SDK essaiera les autres identifiants disponibles.")

    import anthropic

    try:
        run(cfg, limit=args.limit, retry_failed=args.retry_failed)
    except KeyboardInterrupt:
        log.warning("Interruption : les factures déjà traitées sont enregistrées dans le checkpoint.")
        return 130
    except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
        log.error("Authentification refusée : vérifiez ANTHROPIC_API_KEY (%s).", exc.__class__.__name__)
        return 2
    except anthropic.NotFoundError:
        log.error("Modèle « %s » introuvable : vérifiez CLAUDE_MODEL dans le fichier .env.", cfg.model)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
