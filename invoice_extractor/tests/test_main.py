"""Tests unitaires : validation, montants tunisiens, zéros initiaux, doublons,
images, checkpoint et fichiers CSV. Aucun appel réel à l'API."""

import csv
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main  # noqa: E402

REFERENCE = {
    "nom_client": "LOTFI GRAMI",
    "numero_facture": "F2602344",
    "date_facture": "27/08/2026",
    "montant_ttc": "100,470",
    "matricule_fiscal": "08444522",
}


# --------------------------------------------------------------------------- #
# Montants tunisiens
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("raw, expected", [
    ("100,470", "100,470"),
    ("100.470", "100,470"),
    ("1 234,567", "1234,567"),
    ("1.234,567", "1234,567"),
    ("1,234.567", "1234,567"),
    ("1 234 567,890", "1234567,890"),
    ("100,470 DT", "100,470"),
    ("100,470DT", "100,470"),
    ("TND 100,470", "100,470"),
    ("0,500", "0,500"),
    ("12 345,000", "12345,000"),
])
def test_montants_tunisiens_valides(raw, expected):
    value, reason = main.normalize_amount(raw)
    assert value == expected
    assert reason is None


def test_montant_trois_decimales_conservees():
    value, _ = main.normalize_amount("100,400")
    assert value == "100,400"  # le zéro final n'est pas perdu


@pytest.mark.parametrize("raw, expected", [("100,47", "100,470"), ("100", "100,000"),
                                           ("1.234.567", "1234567,000")])
def test_montant_sans_trois_decimales_est_signale(raw, expected):
    value, reason = main.normalize_amount(raw)
    assert value == expected
    assert reason is not None and "trois décimales" in reason


def test_montant_plus_de_trois_decimales_non_modifie():
    value, reason = main.normalize_amount("100,4705")
    assert value == "100,4705"
    assert "plus de trois décimales" in reason


@pytest.mark.parametrize("raw", ["abc", "12a,500"])
def test_montant_non_numerique(raw):
    value, reason = main.normalize_amount(raw)
    assert value == raw
    assert "non numérique" in reason


def test_montant_absent():
    assert main.normalize_amount(None) == (None, None)
    assert main.normalize_amount("  ") == (None, None)


# --------------------------------------------------------------------------- #
# Dates
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("raw, expected", [
    ("27/08/2026", "27/08/2026"),
    ("27-08-2026", "27/08/2026"),
    ("27.08.2026", "27/08/2026"),
    ("7/8/2026", "07/08/2026"),
    ("27/08/26", "27/08/2026"),
    ("2026-08-27", "27/08/2026"),
    ("27 / 08 / 2026", "27/08/2026"),
])
def test_dates_normalisees(raw, expected):
    value, reason = main.normalize_date(raw)
    assert value == expected
    assert reason is None


def test_date_impossible_conservee_et_signalee():
    value, reason = main.normalize_date("31/02/2026")
    assert value == "31/02/2026"
    assert "impossible" in reason


def test_date_format_inconnu():
    value, reason = main.normalize_date("août 2026")
    assert value == "août 2026"
    assert "non reconnu" in reason


# --------------------------------------------------------------------------- #
# Matricule fiscal : zéros initiaux
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("raw", ["08444522", "0001234/A/M/000", "000123A", "0123456-B"])
def test_matricule_fiscal_conserve_zeros_initiaux(raw):
    value, reason = main.normalize_tax_id(raw)
    assert value == raw
    assert isinstance(value, str)
    assert reason is None


def test_matricule_fiscal_jamais_converti_en_nombre():
    data, _ = main.validate_extraction({**REFERENCE, "matricule_fiscal": "00012345"})
    assert data["matricule_fiscal"] == "00012345"


# --------------------------------------------------------------------------- #
# Validation globale
# --------------------------------------------------------------------------- #

def test_exemple_de_reference():
    data, reasons = main.validate_extraction(dict(REFERENCE))
    assert data == REFERENCE
    assert reasons == []


def test_champs_absents_detectes_et_laisses_vides():
    raw = {**REFERENCE, "matricule_fiscal": None, "date_facture": "illisible"}
    data, reasons = main.validate_extraction(raw)
    assert data["matricule_fiscal"] is None
    assert data["date_facture"] is None
    assert any("matricule fiscal" in r for r in reasons)
    assert any("date de facture" in r for r in reasons)


def test_champ_inattendu_refuse():
    with pytest.raises(Exception):
        main.validate_extraction({**REFERENCE, "tva": "12,000"})


def test_numero_facture_conserve_lettres_et_chiffres():
    assert main.normalize_invoice_number("F2602344") == ("F2602344", None)
    assert main.normalize_invoice_number("N° F 2602344")[0] == "F2602344"


def test_parse_json_avec_bloc_markdown():
    text = "```json\n" + json.dumps(REFERENCE) + "\n```"
    assert main.parse_model_json(text) == REFERENCE


# --------------------------------------------------------------------------- #
# Doublons
# --------------------------------------------------------------------------- #

def test_doublons_detectes_sans_suppression():
    rows = [
        {"file": "a.jpg", "data": {**REFERENCE}},
        {"file": "b.jpg", "data": {**REFERENCE, "numero_facture": "f2602344 "}},
        {"file": "c.jpg", "data": {**REFERENCE, "numero_facture": "F999"}},
        {"file": "d.jpg", "data": {**REFERENCE, "numero_facture": None}},
    ]
    dups = main.find_duplicates(rows)
    assert list(dups) == ["F2602344"]
    assert [r["file"] for r in dups["F2602344"]] == ["a.jpg", "b.jpg"]
    assert len(rows) == 4


# --------------------------------------------------------------------------- #
# Images
# --------------------------------------------------------------------------- #

def test_target_size_pas_de_redimensionnement_inutile():
    assert main.target_size(1200, 1600, 2576, 4784) == (1200, 1600)


def test_target_size_respecte_les_limites():
    w, h = main.target_size(4000, 3000, 2576, 4784)
    assert max(w, h) <= 2576
    assert -(-w // 28) * -(-h // 28) <= 4784
    assert abs(w / h - 4000 / 3000) < 0.01


def test_prepare_image_exif_et_original_intact(tmp_path):
    path = tmp_path / "Facture.JPG"
    img = Image.new("RGB", (400, 200), "white")
    exif = img.getexif()
    exif[0x0112] = 6  # rotation 90°
    img.save(path, exif=exif)
    before = path.read_bytes()

    media_type, b64, info = main.prepare_image(path)
    assert media_type == "image/jpeg"
    assert info["sent_size"] == [200, 400]  # orientation corrigée
    assert path.read_bytes() == before      # fichier original inchangé


def test_list_images_insensible_a_la_casse(tmp_path):
    for name in ["f10.JPG", "f2.jpeg", "f1.Png", "notes.txt"]:
        (tmp_path / name).write_bytes(b"x")
    assert [p.name for p in main.list_images(tmp_path)] == ["f1.Png", "f2.jpeg", "f10.JPG"]


# --------------------------------------------------------------------------- #
# Bout en bout avec un faux client (checkpoint, reprise, CSV)
# --------------------------------------------------------------------------- #

class FakeMessages:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text=json.dumps(answer))],
            usage=SimpleNamespace(input_tokens=1000, output_tokens=50,
                                  cache_read_input_tokens=0, cache_creation_input_tokens=0),
        )


def make_cfg(tmp_path):
    inp = tmp_path / "factures"
    inp.mkdir()
    return main.Config(
        input_dir=inp, output_dir=tmp_path / "output", checkpoint_dir=tmp_path / "checkpoints",
        model="test-model", max_workers=1, max_retries=3,
        price_input_per_mtok=4.0, price_output_per_mtok=20.0,
    )


def write_image(path, color="white"):
    Image.new("RGB", (300, 400), color).save(path)


def read_csv(path):
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")  # BOM UTF-8
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f, delimiter=";"))


def test_bout_en_bout_et_reprise(tmp_path, monkeypatch):
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    cfg = make_cfg(tmp_path)
    main.setup_logging(cfg.output_dir)
    write_image(cfg.input_dir / "facture_001.jpg", "white")
    write_image(cfg.input_dir / "facture_002.jpg", "gray")
    write_image(cfg.input_dir / "facture_003.jpg", "black")

    second = {**REFERENCE, "nom_client": "SOCIETE X", "matricule_fiscal": "0001234/A/M/000",
              "montant_ttc": "1.234,5"}
    fake = FakeMessages([dict(REFERENCE), second, {"pas": "bon"}, {"pas": "bon"}, {"pas": "bon"}])
    client = SimpleNamespace(messages=fake)

    report = main.run(cfg, client=client)
    assert report["statistiques"]["reussites"] == 2
    assert report["statistiques"]["erreurs"] == 1
    assert len(fake.calls) == 5  # 1 + 1 + 3 tentatives
    assert fake.calls[0]["system"] == main.SYSTEM_PROMPT
    assert fake.calls[0]["output_config"]["format"]["type"] == "json_schema"
    assert report["cout_estime_usd_cumule"] == pytest.approx((5000 * 4 + 250 * 20) / 1e6)

    rows = read_csv(cfg.output_dir / "factures.csv")
    assert rows[0] == main.CSV_COLUMNS
    assert rows[1] == ["LOTFI GRAMI", "F2602344", "27/08/2026", "100,470", "08444522"]
    assert rows[2] == ["SOCIETE X", "F2602344", "27/08/2026", "1234,500", "0001234/A/M/000"]
    text = (cfg.output_dir / "factures.csv").read_text(encoding="utf-8-sig")
    assert text.splitlines()[1] == "LOTFI GRAMI;F2602344;27/08/2026;100,470;08444522"

    dups = read_csv(cfg.output_dir / "doublons.csv")
    assert [r[1] for r in dups[1:]] == ["facture_001.jpg", "facture_002.jpg"]
    review = read_csv(cfg.output_dir / "factures_a_verifier.csv")
    assert {r[0] for r in review[1:]} == {"facture_001.jpg", "facture_002.jpg"}
    errors = read_csv(cfg.output_dir / "erreurs.csv")
    assert [r[0] for r in errors[1:]] == ["facture_003.jpg"]
    assert (cfg.output_dir / "processing.log").exists()

    # Reprise : rien n'est retraité, aucun appel API.
    fake.calls.clear()
    main.run(cfg, client=client)
    assert fake.calls == []

    # Relance des erreurs uniquement.
    fake.answers = [{**REFERENCE, "numero_facture": "F3"}]
    report = main.run(cfg, retry_failed=True, client=client)
    assert len(fake.calls) == 1
    assert report["statistiques"]["erreurs"] == 0
    assert report["statistiques"]["reussites"] == 3

    checkpoint = json.loads((cfg.checkpoint_dir / "checkpoint.json").read_text(encoding="utf-8"))
    entry = next(e for e in checkpoint["entries"].values() if e["file"] == "facture_003.jpg")
    assert entry["status"] == "success"
    assert len(entry["sha256"]) == 64


def test_mode_test_limite(tmp_path):
    cfg = make_cfg(tmp_path)
    main.setup_logging(cfg.output_dir)
    for i in range(1, 8):
        write_image(cfg.input_dir / f"facture_{i:03d}.jpg", (i * 30, 0, 0))
    fake = FakeMessages([{**REFERENCE, "numero_facture": f"F{i}"} for i in range(5)])
    report = main.run(cfg, limit=5, client=SimpleNamespace(messages=fake))
    assert len(fake.calls) == 5
    assert report["statistiques"]["factures_restantes"] == 2


def test_erreur_429_puis_succes(tmp_path, monkeypatch):
    import anthropic
    import httpx2 as httpx

    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    cfg = make_cfg(tmp_path)
    main.setup_logging(cfg.output_dir)
    write_image(cfg.input_dir / "facture_001.jpg")
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    resp = httpx.Response(429, request=req, headers={"retry-after": "1"})
    err = anthropic.RateLimitError("rate limited", response=resp, body=None)
    fake = FakeMessages([err, dict(REFERENCE)])
    report = main.run(cfg, client=SimpleNamespace(messages=fake))
    assert report["statistiques"]["reussites"] == 1
    assert report["correspondance"][0]["tentatives"] == 2
