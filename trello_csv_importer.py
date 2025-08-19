#!/usr/bin/env python3
"""Import tasks from CSV into Trello using its REST API.

Example .env file::

    TRELLO_KEY=tu_key
    TRELLO_TOKEN=tu_token

Example CSV::

    BoardName,ListName,CardName,Description,Priority,Labels,Due
    "Proyecto JWJ","Full Stack – Monolítico (CI4)","Inicializar proyecto monolítico CI4","Configurar estructura MVC, .env, Composer","Alta","Backend,CI4","2025-09-01"
    "Proyecto JWJ","Full Stack – Monolítico (CI4)","Diseño de esquema + migraciones (BD)","Tablas: reservas/clientes/usuarios/roles...","Alta","DB","2025-09-02"
    "Proyecto JWJ","Full Stack – Monolítico (CI4)","Stripe Checkout – Crear sesión de pago","Sesión por reserva, guardar id_txn","Media","Pagos",""

Usage::

    python trello_csv_importer.py --csv /ruta/archivo.csv --default-board "Proyecto JWJ" --skip-duplicates
"""
from __future__ import annotations

import argparse
import csv
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Set

import requests
from dotenv import load_dotenv

BASE_URL = "https://api.trello.com"
RATE_LIMIT_SLEEP = 0.5

logger = logging.getLogger(__name__)


class TrelloError(RuntimeError):
    """Simple wrapper for Trello related errors."""


@dataclass
class Summary:
    boards_created: Set[str]
    lists_created: int = 0
    labels_created: int = 0
    cards_created: int = 0
    cards_skipped: int = 0

    def report(self) -> str:
        return (
            f"Tableros creados: {len(self.boards_created)}\n"
            f"Listas creadas: {self.lists_created}\n"
            f"Etiquetas creadas: {self.labels_created}\n"
            f"Tarjetas creadas: {self.cards_created}\n"
            f"Tarjetas omitidas: {self.cards_skipped}"
        )


# Caches for entities already retrieved/created
_board_cache: Dict[str, str] = {}
_list_cache: Dict[str, Dict[str, str]] = {}
_label_cache: Dict[str, Dict[str, str]] = {}
_cards_cache: Dict[str, Set[str]] = {}


# Priority mapping to label names and colors
PRIORITY_LABELS = {
    "Alta": ("Prioridad: Alta", "red"),
    "Media": ("Prioridad: Media", "yellow"),
    "Baja": ("Prioridad: Baja", "green"),
}


def request(
    method: str,
    url: str,
    params: Optional[Dict[str, Any]] = None,
    json: Optional[Dict[str, Any]] = None,
    retries: int = 3,
) -> Any:
    """Perform an HTTP request to Trello with retries on 429/5xx."""
    global RATE_LIMIT_SLEEP

    auth_params = {
        "key": os.environ["TRELLO_KEY"],
        "token": os.environ["TRELLO_TOKEN"],
    }
    if params:
        auth_params.update(params)

    for attempt in range(retries):
        if RATE_LIMIT_SLEEP:
            time.sleep(RATE_LIMIT_SLEEP)
        try:
            response = requests.request(
                method, f"{BASE_URL}{url}", params=auth_params, json=json
            )
            if response.status_code in {429} or 500 <= response.status_code < 600:
                raise requests.HTTPError(response.text, response=response)
            response.raise_for_status()
            if response.text:
                return response.json()
            return None
        except requests.HTTPError as exc:  # type: ignore[assignment]
            status = exc.response.status_code if exc.response else "?"
            if attempt < retries - 1 and status in {429} or 500 <= status < 600:
                wait = 2 ** attempt
                logger.warning(
                    "Request failed with status %s. Retrying in %ss", status, wait
                )
                time.sleep(wait)
            else:
                raise TrelloError(f"Trello request failed: {status} {exc}") from exc


def get_or_create_board(name: str, summary: Summary) -> str:
    """Return board ID; create board if necessary."""
    if name in _board_cache:
        return _board_cache[name]
    payload = request("POST", "/1/boards/", params={"name": name})
    board_id = payload["id"]
    _board_cache[name] = board_id
    summary.boards_created.add(name)
    logger.info("Tablero creado: %s", name)
    return board_id


def _load_lists(board_id: str) -> None:
    lists = request("GET", f"/1/boards/{board_id}/lists", params={"cards": "none"})
    _list_cache[board_id] = {lst["name"]: lst["id"] for lst in lists}


def get_or_create_list(board_id: str, name: str, summary: Summary) -> str:
    if board_id not in _list_cache:
        _load_lists(board_id)
    board_lists = _list_cache.setdefault(board_id, {})
    if name in board_lists:
        return board_lists[name]
    payload = request("POST", "/1/lists", params={"name": name, "idBoard": board_id})
    list_id = payload["id"]
    board_lists[name] = list_id
    summary.lists_created += 1
    logger.info("Lista creada: %s", name)
    return list_id


def _load_labels(board_id: str) -> None:
    labels = request("GET", f"/1/boards/{board_id}/labels")
    _label_cache[board_id] = {lbl["name"].lower(): lbl["id"] for lbl in labels if lbl["name"]}


def get_or_create_label(
    board_id: str, name: str, summary: Summary, color: Optional[str] = None
) -> str:
    if board_id not in _label_cache:
        _load_labels(board_id)
    board_labels = _label_cache.setdefault(board_id, {})
    key = name.lower()
    if key in board_labels:
        return board_labels[key]
    payload = request(
        "POST",
        "/1/labels",
        params={"name": name, "color": color, "idBoard": board_id},
    )
    label_id = payload["id"]
    board_labels[key] = label_id
    summary.labels_created += 1
    logger.info("Etiqueta creada: %s", name)
    return label_id


def find_existing_cards(list_id: str) -> Set[str]:
    if list_id not in _cards_cache:
        cards = request("GET", f"/1/lists/{list_id}/cards", params={"fields": "name"})
        _cards_cache[list_id] = {card["name"] for card in cards}
    return _cards_cache[list_id]


def create_card(
    list_id: str,
    name: str,
    desc: str,
    label_ids: Optional[Iterable[str]],
    due: Optional[str],
    summary: Summary,
) -> str:
    params: Dict[str, Any] = {"name": name, "idList": list_id}
    if desc:
        params["desc"] = desc
    if label_ids:
        params["idLabels"] = list(label_ids)
    if due:
        params["due"] = due
    payload = request("POST", "/1/cards", params=params)
    card_id = payload["id"]
    find_existing_cards(list_id).add(name)
    summary.cards_created += 1
    logger.info("Tarjeta creada: %s", name)
    return card_id


def _parse_labels(raw: str) -> List[str]:
    return [lbl.strip() for lbl in raw.split(",") if lbl.strip()]


def process_csv(path: str, args: argparse.Namespace, summary: Summary) -> None:
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            board_name = (row.get("BoardName") or "").strip() or args.default_board
            if not board_name:
                logger.error(
                    "Fila sin BoardName y --default-board no especificado. Abortando."
                )
                raise TrelloError("BoardName requerido")
            list_name = (row.get("ListName") or "").strip()
            card_name = (row.get("CardName") or "").strip()
            if not list_name or not card_name:
                logger.warning("Fila incompleta, se omite: %s", row)
                summary.cards_skipped += 1
                continue

            board_id = get_or_create_board(board_name, summary)
            list_id = get_or_create_list(board_id, list_name, summary)

            existing = find_existing_cards(list_id)
            if args.skip_duplicates and card_name in existing:
                logger.info("Tarjeta duplicada omitida: %s", card_name)
                summary.cards_skipped += 1
                continue

            labels: List[str] = []
            priority = (row.get("Priority") or "").strip()
            if priority in PRIORITY_LABELS:
                lbl_name, color = PRIORITY_LABELS[priority]
                label_id = get_or_create_label(board_id, lbl_name, summary, color=color)
                labels.append(label_id)
            custom_labels = _parse_labels(row.get("Labels", ""))
            for lbl in custom_labels:
                label_id = get_or_create_label(board_id, lbl, summary, color=None)
                labels.append(label_id)

            desc = (row.get("Description") or "").strip()
            due = (row.get("Due") or "").strip() or None
            create_card(list_id, card_name, desc, labels, due, summary)


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Importar CSV a Trello")
    parser.add_argument("--csv", required=True, help="Ruta al archivo CSV")
    parser.add_argument(
        "--skip-duplicates",
        action="store_true",
        help="No crear tarjetas duplicadas en la misma lista",
    )
    parser.add_argument(
        "--default-board",
        help="Nombre del tablero a usar si BoardName está vacío",
    )
    parser.add_argument(
        "--rate-limit-sleep",
        type=float,
        default=0.5,
        help="Segundos a esperar entre llamadas a la API",
    )
    args = parser.parse_args()

    missing = [var for var in ("TRELLO_KEY", "TRELLO_TOKEN") if not os.getenv(var)]
    if missing:
        raise TrelloError(f"Faltan variables de entorno: {', '.join(missing)}")

    global RATE_LIMIT_SLEEP
    RATE_LIMIT_SLEEP = args.rate_limit_sleep

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    summary = Summary(boards_created=set())
    try:
        process_csv(args.csv, args, summary)
    except TrelloError as exc:
        logger.error(str(exc))
        raise SystemExit(1) from exc

    print(summary.report())


if __name__ == "__main__":
    main()
