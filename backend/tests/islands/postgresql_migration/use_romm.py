"""Use a copied database as RomM does. Run in a process whose settings point to it."""

from typing import Any

from tests.factories import make_platform, make_rom
from tests.islands.postgresql_migration.full_database import ID_STEP

from config import ROMM_DB_DRIVER
from handler.database import (
    db_collection_handler,
    db_rom_handler,
    db_user_handler,
)
from models.user import User


def _found(**filters: Any) -> set[int]:
    return {
        (rom.id - 100) // ID_STEP for rom in db_rom_handler.get_roms_scalar(**filters)
    }


def main() -> None:
    assert ROMM_DB_DRIVER == "postgresql"

    assert _found(search_term="RESUME") == {2, 3}
    assert _found(search_term="name é") == {0, 1}
    # Rows 1 and 2 hold no genres.
    assert _found(genres=["RPG"]) == {0, 3, 4}
    genres = db_collection_handler.get_virtual_collections(type="genre")
    # PostgreSQL tells the two spellings of the genre apart.
    assert {"RPG", "rpg"} <= {collection.name for collection in genres}

    user = db_user_handler.get_user(100)
    assert user is not None
    by_name = db_user_handler.get_user_by_username(user.username.swapcase())
    assert by_name is not None and by_name.id == user.id

    rom = make_rom(make_platform("new"), "Brand New Game")
    db_user_handler.add_user(
        User(username="newcomer", hashed_password="x", email="new@example.com")
    )
    found = db_rom_handler.get_roms_scalar(search_term="brand")
    assert [found_rom.id for found_rom in found] == [rom.id]


if __name__ == "__main__":
    main()
