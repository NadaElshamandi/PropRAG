"""
Fill in embeddings for listings that were saved without one.

    uv run python -m scripts.backfill_embeddings

Uses the same model and the same text recipe as DBClient.upsert_listing:
description (or title), followed by the structured specs.
"""
import logging

from scrapers.db import DBClient

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("backfill")


def embed_text(row: dict) -> str:
    text = (row.get("description") or row.get("title") or "").strip()
    if not text:
        return ""
    specs = []
    if row.get("bedrooms"):
        specs.append(f"{row['bedrooms']} bedrooms")
    if row.get("bathrooms"):
        specs.append(f"{row['bathrooms']} bathrooms")
    if row.get("area_sqm"):
        specs.append(f"{row['area_sqm']} sqm")
    if row.get("price_egp"):
        specs.append(f"EGP {row['price_egp']}")
    return f"{text}. {' '.join(specs)}." if specs else text


def main() -> None:
    db = DBClient()
    rows = (
        db.supabase.table("listings")
        .select("id, external_id, title, description, bedrooms, bathrooms, area_sqm, price_egp")
        .is_("embedding", "null")
        .execute()
        .data
    )
    log.info(f"{len(rows)} listings without an embedding")
    fixed = 0
    for row in rows:
        vector = db.generate_embedding(embed_text(row))
        if not vector:
            log.warning(f"  skipped {row['external_id']}: no text or the model failed")
            continue
        db.supabase.table("listings").update({"embedding": vector}).eq("id", row["id"]).execute()
        fixed += 1
    log.info(f"Filled {fixed} of {len(rows)}")


if __name__ == "__main__":
    main()
