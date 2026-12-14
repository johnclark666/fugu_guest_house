"""
Publie la suite de la fresque sur Instagram via l'API Graph, en lisant/mettant
à jour un fichier d'état local (state.json) pour savoir où on en est.

Conçu pour être appelé par un workflow GitHub Actions programmé 3 fois par
jour. Chaque exécution publie les vignettes qui manquent pour COMPLÉTER LA
LIGNE EN COURS (3 si on est au début d'une ligne, 1 ou 2 si une ligne a été
interrompue lors d'un run précédent) : la fresque reste ainsi toujours
alignée sur des lignes de 3.

Pour éviter de laisser une ligne incomplète, le run fonctionne en deux phases :
  1. PRÉPARATION : création et vérification des containers de toutes les
     vignettes du groupe. Rien n'est visible sur Instagram à ce stade ; si
     quelque chose échoue ici, aucune vignette n'est publiée.
  2. PUBLICATION : les vignettes sont publiées dans l'ordre, avec une pause
     aléatoire entre chacune.

Variables d'environnement attendues (fournies en secrets GitHub) :
  - IG_USER_ID       : l'ID du compte Instagram Business (the_fugu_guest_house)
  - IG_ACCESS_TOKEN  : le token System User (longue durée / permanent)
  - GITHUB_REPOSITORY : fourni automatiquement par GitHub Actions (owner/repo)
"""

import json
import os
import sys
import time
import random
import requests

GRAPH_API_VERSION = "v25.0"
GRAPH_API_BASE = f"https://graph.facebook.com/{GRAPH_API_VERSION}"

TOTAL_TILES = 939
TILES_DIR = "tiles"          # dossier du repo contenant 1.jpg, 2.jpg, ...
STATE_FILE = "state.json"
CAPTIONS_FILE = "captions.txt"  # une phrase par ligne, cycle une fois épuisé
BRANCH = "main"

ROW_SIZE = 3   # nombre de vignettes par ligne de la fresque (3 colonnes)

# Jitter aléatoire avant la 1ère publication du groupe, pour ne pas
# publier pile à l'heure cron (0 à 15 minutes).
MAX_JITTER_SECONDS = 15 * 60

# Pause aléatoire ENTRE les publications d'un même groupe (30s à 2 minutes),
# pour que les 3 vignettes d'une ligne arrivent rapidement mais pas exactement
# au même instant.
MIN_GAP_SECONDS = 30
MAX_GAP_SECONDS = 2 * 60


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {"next_index": 1}
    with open(STATE_FILE, "r") as f:
        return json.load(f)


def save_state(state: dict):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def get_image_url(index: int) -> str:
    repo = os.environ["GITHUB_REPOSITORY"]  # ex: "tonpseudo/fresque-repo"
    return f"https://raw.githubusercontent.com/{repo}/{BRANCH}/{TILES_DIR}/{index}.jpg"


_captions_cache = None


def load_captions() -> list[str]:
    global _captions_cache
    if _captions_cache is None:
        with open(CAPTIONS_FILE, "r", encoding="utf-8") as f:
            _captions_cache = [line.strip() for line in f if line.strip()]
        if not _captions_cache:
            raise RuntimeError(f"{CAPTIONS_FILE} est vide ou introuvable.")
    return _captions_cache


def get_caption(index: int) -> str:
    captions = load_captions()
    return captions[(index - 1) % len(captions)]


def _raise_with_detail(resp: requests.Response):
    """Comme raise_for_status(), mais affiche le corps de la réponse
    (le message d'erreur détaillé de Meta) avant de lever l'exception."""
    if not resp.ok:
        print(f"--- Réponse d'erreur brute de Meta ({resp.status_code}) ---")
        print(resp.text)
        print("---------------------------------------------------------")
    resp.raise_for_status()


def create_media_container(ig_user_id: str, access_token: str, image_url: str, caption: str, retries: int = 4) -> str:
    """Crée le container. On réessaie (backoff croissant) sur les aléas
    passagers :
      - Meta n'arrive pas à récupérer l'image (subcode 2207052), par exemple
        juste après un gros push vers GitHub ;
      - erreur serveur côté Meta (HTTP 5xx, ou code 1 / 2 "unknown error" /
        "service temporarily unavailable") ;
      - coupure réseau ou timeout.
    Créer un container deux fois est sans risque : rien n'est publié tant que
    media_publish n'est pas appelé."""
    backoff = 20
    for attempt in range(1, retries + 1):
        try:
            resp = requests.post(
                f"{GRAPH_API_BASE}/{ig_user_id}/media",
                data={
                    "image_url": image_url,
                    "caption": caption,
                    "access_token": access_token,
                },
                timeout=30,
            )
        except requests.exceptions.RequestException as e:
            if attempt < retries:
                print(f"Erreur réseau ({e}) (tentative {attempt}/{retries}), nouvel essai dans {backoff}s...")
                time.sleep(backoff)
                backoff *= 2
                continue
            raise

        if resp.ok:
            return resp.json()["id"]

        try:
            body = resp.json()
        except ValueError:
            body = {}
        error = body.get("error", {})
        fetch_failed = error.get("error_subcode") == 2207052   # "Media download has failed"
        server_error = resp.status_code >= 500 or error.get("code") in (1, 2)

        print(f"--- Réponse d'erreur brute de Meta ({resp.status_code}) ---")
        print(resp.text)
        print("---------------------------------------------------------")

        if (fetch_failed or server_error) and attempt < retries:
            print(f"Aléa côté Meta (tentative {attempt}/{retries}), nouvel essai dans {backoff}s...")
            time.sleep(backoff)
            backoff *= 2
            continue

        resp.raise_for_status()


def wait_until_ready(creation_id: str, access_token: str, timeout_seconds: int = 120):
    """Attend que le container soit prêt (FINISHED) avant de publier."""
    start = time.time()
    while time.time() - start < timeout_seconds:
        resp = requests.get(
            f"{GRAPH_API_BASE}/{creation_id}",
            params={"fields": "status_code", "access_token": access_token},
            timeout=30,
        )
        _raise_with_detail(resp)
        status = resp.json().get("status_code")

        if status == "FINISHED":
            time.sleep(5)  # petit tampon avant de publier, évite les faux "pas encore prêt"
            return
        if status == "ERROR":
            raise RuntimeError(f"Le container {creation_id} est passé en erreur côté Instagram.")

        time.sleep(5)

    raise TimeoutError(f"Le container {creation_id} n'est pas prêt après {timeout_seconds}s.")


def publish_container(ig_user_id: str, access_token: str, creation_id: str, retries: int = 6) -> str:
    """Publie le container. Meta renvoie parfois "media is not ready"
    (subcode 2207027) même après un status_code FINISHED — un aléa
    transitoire côté serveur. On réessaie avec un backoff croissant
    avant d'abandonner pour de bon."""
    backoff = 15
    for attempt in range(1, retries + 1):
        resp = requests.post(
            f"{GRAPH_API_BASE}/{ig_user_id}/media_publish",
            data={
                "creation_id": creation_id,
                "access_token": access_token,
            },
            timeout=30,
        )
        if resp.ok:
            return resp.json()["id"]

        body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        subcode = body.get("error", {}).get("error_subcode")
        not_ready = subcode == 2207027

        print(f"--- Réponse d'erreur brute de Meta ({resp.status_code}) ---")
        print(resp.text)
        print("---------------------------------------------------------")

        if not_ready and attempt < retries:
            print(f"Media pas encore prêt (tentative {attempt}/{retries}), nouvel essai dans {backoff}s...")
            time.sleep(backoff)
            backoff *= 2
            continue

        resp.raise_for_status()  # épuise les tentatives ou erreur non transitoire -> on lève


def prepare_tile(ig_user_id: str, access_token: str, index: int) -> str:
    """Phase 1 : crée le container de la vignette et attend qu'il soit prêt.
    Rien n'est publié ni visible sur Instagram à ce stade."""
    image_url = get_image_url(index)
    caption = get_caption(index)

    print(f"[{index}/{TOTAL_TILES}] Création du container pour {image_url} ...")
    creation_id = create_media_container(ig_user_id, access_token, image_url, caption)

    print(f"[{index}/{TOTAL_TILES}] Attente que le container soit prêt...")
    wait_until_ready(creation_id, access_token)
    return creation_id


def main():
    ig_user_id = os.environ["IG_USER_ID"]
    access_token = os.environ["IG_ACCESS_TOKEN"]

    state = load_state()
    index = state["next_index"]

    if index > TOTAL_TILES:
        print(f"Toutes les {TOTAL_TILES} vignettes ont déjà été publiées. Rien à faire.")
        return

    # On ne publie que jusqu'à la fin de la ligne en cours : 3 vignettes si on
    # est au début d'une ligne, 1 ou 2 si une ligne a été interrompue.
    position_in_row = (index - 1) % ROW_SIZE
    count = min(ROW_SIZE - position_in_row, TOTAL_TILES - index + 1)
    batch = list(range(index, index + count))

    print(f"Groupe de {count} vignette(s) : {batch[0]} à {batch[-1]}.")
    if position_in_row != 0:
        print(f"(une ligne avait été interrompue : on la termine, il manque {count} vignette(s))")

    jitter = random.randint(0, MAX_JITTER_SECONDS)
    print(f"Attente de {jitter}s (jitter de début de groupe)...")
    time.sleep(jitter)

    # ---- Phase 1 : préparation de tous les containers (rien n'est publié) ----
    prepared = []
    for idx in batch:
        try:
            creation_id = prepare_tile(ig_user_id, access_token, idx)
        except Exception as e:
            print(f"✗ Échec de la préparation de la vignette {idx}/{TOTAL_TILES} : {e}", file=sys.stderr)
            print("Aucune vignette n'a été publiée pendant ce run : rien n'a changé sur Instagram.")
            sys.exit(1)
        prepared.append((idx, creation_id))

    # ---- Phase 2 : publication dans l'ordre, avec pause aléatoire entre chaque ----
    for k, (idx, creation_id) in enumerate(prepared):
        if k > 0:
            pause = random.randint(MIN_GAP_SECONDS, MAX_GAP_SECONDS)
            print(f"Pause de {pause}s avant la vignette suivante ({k + 1}/{len(prepared)})...")
            time.sleep(pause)

        try:
            print(f"[{idx}/{TOTAL_TILES}] Publication...")
            media_id = publish_container(ig_user_id, access_token, creation_id)
        except Exception as e:
            print(f"✗ Échec de la publication de la vignette {idx}/{TOTAL_TILES} : {e}", file=sys.stderr)
            if k > 0:
                print(f"⚠ Ligne incomplète : {k} vignette(s) publiée(s) sur {len(prepared)}. "
                      f"Le prochain run terminera la ligne en repartant à la vignette {idx}.", file=sys.stderr)
            sys.exit(1)

        print(f"✓ Vignette {idx}/{TOTAL_TILES} publiée avec succès (media id: {media_id}).")
        state["next_index"] = idx + 1
        save_state(state)


if __name__ == "__main__":
    main()
