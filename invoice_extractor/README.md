# Extraction automatique de factures JPG vers CSV

Application Python qui lit des photos ou scans de factures tunisiennes (JPG, JPEG, PNG) et produit un fichier CSV avec **une ligne par facture**, grâce à Claude Vision (API Anthropic). Aucun OCR intermédiaire : chaque image est envoyée directement à Claude.

Champs extraits :

| Colonne | Contenu |
|---|---|
| `nom_client` | valeur devant « Client : » |
| `numero_facture` | identifiant devant « FACTURE N° » |
| `date_facture` | date devant « Du : », au format JJ/MM/AAAA |
| `montant_ttc` | total final devant « Total T.T.C », 3 décimales, virgule décimale |
| `matricule_fiscal` | « M.F. » du **client** (jamais celui de l'émetteur), en texte |

## 1. Installation

Python 3.11 ou supérieur.

```bash
cd invoice_extractor
python -m venv .venv
source .venv/bin/activate          # Windows : .venv\Scripts\activate
pip install -r requirements.txt
```

## 2. Configuration

```bash
cp .env.example .env               # Windows : copy .env.example .env
```

Puis éditez `.env` :

| Variable | Rôle | Défaut |
|---|---|---|
| `ANTHROPIC_API_KEY` | votre clé API (console.anthropic.com) | obligatoire |
| `CLAUDE_MODEL` | identifiant du modèle Claude à utiliser | `claude-opus-5-5` si vide |
| `INPUT_DIR` | dossier des images | `./factures` |
| `OUTPUT_DIR` | dossier des résultats | `./output` |
| `MAX_WORKERS` | nombre de factures traitées en parallèle | `3` |
| `MAX_RETRIES` | tentatives max par image | `3` |
| `CLAUDE_EFFORT` | (facultatif) `low`, `medium`, `high`, `xhigh`, `max` | défaut du modèle |
| `STRUCTURED_OUTPUTS` | (facultatif) `auto`, `on`, `off` | `auto` |
| `REQUESTS_PER_MINUTE` | (facultatif) plafond de requêtes/minute côté client | `0` (aucun) |
| `PRICE_INPUT_PER_MTOK` / `PRICE_OUTPUT_PER_MTOK` | (facultatif) tarifs en USD par million de tokens, pour estimer le coût | vide |

Le modèle n'est pas figé dans le code : changez simplement `CLAUDE_MODEL` lorsque de nouveaux modèles sortent (liste à jour dans la documentation Anthropic, page « Models »). Pour l'estimation du coût, recopiez les tarifs du modèle choisi depuis la page des prix Anthropic.

La clé API n'est jamais écrite dans le code ni dans les logs, et le fichier `.env` est exclu de Git.

## 3. Utilisation

Déposez les images dans `factures/` puis, depuis le dossier `invoice_extractor/` :

```bash
# Test sur les 5 premières factures (recommandé avant le traitement complet)
python main.py --limit 5

# Traitement complet
python main.py

# Dossier personnalisé
python main.py --input ./mes_factures

# Relancer uniquement les factures en erreur
python main.py --retry-failed
```

Options supplémentaires : `--output DOSSIER`, `--workers N`.

Une barre de progression affiche le nombre de factures traitées, les réussites, les erreurs et les tokens consommés. Un résumé (traitées, restantes, réussites, erreurs, tokens en entrée et en sortie, durée, coût estimé) est affiché à la fin et enregistré dans `processing.log` et `rapport.json`.

## 4. Fichiers produits (`output/`)

| Fichier | Contenu |
|---|---|
| `factures.csv` | les 5 colonnes demandées, une ligne par facture extraite |
| `factures_a_verifier.csv` | nom du fichier, données extraites et motifs de vérification |
| `doublons.csv` | factures partageant le même numéro (aucune n'est supprimée) |
| `erreurs.csv` | images dont le traitement a échoué, avec le message d'erreur |
| `rapport.json` | statistiques globales, tokens, coût estimé et correspondance fichier → données |
| `processing.log` | journal détaillé du traitement |

Format de `factures.csv` :

```
nom_client;numero_facture;date_facture;montant_ttc;matricule_fiscal
LOTFI GRAMI;F2602344;27/08/2026;100,470;08444522
```

- séparateur de colonnes `;`, séparateur décimal `,`, encodage UTF-8 avec BOM ;
- champs manquants laissés vides (jamais inventés) ;
- lignes triées par nom de fichier (`facture_2` avant `facture_10`), donc ordre identique à chaque exécution.

Une facture est placée dans `factures_a_verifier.csv` (en plus de `factures.csv`) lorsque : un champ est absent ou illisible, la date est impossible ou dans un format inconnu, le montant n'a pas exactement trois décimales sur la facture, le numéro de facture ou le matricule a une forme inhabituelle, le numéro de facture existe en double, ou deux fichiers contiennent exactement la même image.

## 5. Ouvrir le CSV dans Excel sans perdre les zéros initiaux

Un double-clic sur `factures.csv` fonctionne, mais Excel convertit alors le matricule fiscal `08444522` en nombre `8444522`. Pour conserver les zéros initiaux, importez le fichier :

1. Ouvrez un classeur vide dans Excel.
2. Onglet **Données** → **À partir d'un fichier texte/CSV** → sélectionnez `factures.csv`.
3. Vérifiez : **Origine du fichier** = `65001 : Unicode (UTF-8)`, **Délimiteur** = `Point-virgule`.
4. Cliquez sur **Transformer les données** (Power Query).
5. Sélectionnez la colonne `matricule_fiscal`, clic droit → **Modifier le type** → **Texte** (choisissez **Remplacer l'étape actuelle** si Excel le demande). Faites de même pour `numero_facture`.
6. Laissez `montant_ttc` en **Nombre décimal** si votre Excel est en français (la virgule est reconnue), sinon en **Texte**.
7. **Fermer et charger**.

Avec l'ancien assistant (Excel 2016 et antérieur, ou **Données → Obtenir des données → Sources héritées → À partir du texte (hérité)**) : choisissez *Délimité*, cochez *Point-virgule*, puis à l'étape 3 sélectionnez la colonne `matricule_fiscal` et cochez **Format des données en colonne : Texte**.

## 6. Reprise automatique et maîtrise des coûts

- Après **chaque** facture, le résultat est écrit immédiatement dans `checkpoints/checkpoint.json` : nom du fichier, empreinte SHA-256, statut, données, erreurs, tentatives et tokens.
- En cas d'interruption (coupure, Ctrl+C), relancez simplement `python main.py` : les factures déjà extraites avec succès ne sont **pas** renvoyées à l'API.
- L'identification se fait par l'empreinte SHA-256 : renommer un fichier ne provoque pas de retraitement ; modifier son contenu, si.
- Les factures en erreur ne sont pas relancées automatiquement (pour ne pas consommer de crédits en boucle) : utilisez `--retry-failed`.
- Deux fichiers identiques (même SHA-256) ne donnent lieu qu'à un seul appel API.
- Pour tout retraiter depuis zéro, supprimez `checkpoints/checkpoint.json`.

## 7. Fiabilité

- 3 tentatives maximum par image (`MAX_RETRIES`) avec backoff exponentiel et aléa, pour les erreurs réseau, les 429 (limite de débit) et les erreurs 5xx / surcharge. Après un 429, tous les workers marquent une pause (en respectant l'en-tête `retry-after`).
- Les erreurs de configuration (clé invalide, modèle inexistant) arrêtent le traitement immédiatement avec un message clair, au lieu de faire échouer les 500 factures une par une.
- Une erreur sur une image (fichier corrompu, refus du modèle…) n'interrompt jamais le lot : elle est consignée dans `erreurs.csv`.
- Les réponses de Claude sont contraintes par un schéma JSON (sorties structurées, `output_config.format`). Si le modèle choisi ne les prend pas en charge, le programme bascule automatiquement sur une validation stricte du JSON (Pydantic). Un JSON invalide compte comme une tentative échouée.

## 8. Traitement des images

- Extensions acceptées : `.jpg`, `.jpeg`, `.png`, quelle que soit la casse.
- Orientation EXIF corrigée automatiquement, conversion en JPEG RGB.
- Redimensionnement **uniquement** si l'image dépasse ce que Claude analyse réellement (2576 px sur le bord long et environ 4784 tokens visuels pour les modèles récents) : on n'envoie pas de pixels que l'API éliminerait, et on ne réduit jamais en dessous. Ajustable via `MAX_IMAGE_LONG_EDGE` et `MAX_IMAGE_VISUAL_TOKENS`.
- Encodage Base64, une image par requête : les informations de plusieurs factures ne peuvent pas se mélanger.
- Les fichiers originaux ne sont jamais modifiés (tout se fait en mémoire).
- Inclinaison, ombres, éclairage et fonds encombrés sont gérés par Claude Vision ; aucune retouche n'est appliquée, pour ne pas dégrader les petits caractères.

## 9. Tests

```bash
python -m pytest -q
```

Les tests couvrent la validation des données, les montants tunisiens, les dates, la conservation des zéros initiaux, la détection des doublons, le traitement des images, la reprise par checkpoint, `--retry-failed`, `--limit` et le format des CSV. Ils n'appellent pas l'API (client simulé).

## 10. Structure

```
invoice_extractor/
├── main.py              # tout le programme
├── requirements.txt
├── .env.example
├── .gitignore
├── README.md
├── tests/test_main.py
├── factures/            # vos images (ignorées par Git)
├── checkpoints/         # checkpoint de reprise (ignoré par Git)
└── output/              # résultats (ignorés par Git)
```
