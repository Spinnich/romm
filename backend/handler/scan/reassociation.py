"""Matching a discovered file to the missing entry it was moved or renamed from."""

from collections import Counter
from collections.abc import Iterable

from adapters.services.sigil import SHARED_TITLE_ID_PLATFORM_SLUGS
from handler.database import db_rom_handler
from handler.filesystem.roms_handler import FSRom, ParsedRomFiles
from models.platform import Platform
from models.rom import Rom, RomFile


def find_shared_fs_names(fs_roms: Iterable[FSRom]) -> frozenset[str]:
    """Return the filenames that more than one discovered file uses."""
    counts = Counter(fs_rom["fs_name"] for fs_rom in fs_roms)
    return frozenset(name for name, count in counts.items() if count > 1)


def _header_title(title_id: str | None, rom_files: Iterable[RomFile]) -> str | None:
    """The disc header's title from the first file holding the ROM's title id."""
    if not title_id:
        return None
    return next(
        (
            f.header_title
            for f in rom_files
            if f.title_id == title_id and f.header_title
        ),
        None,
    )


def find_missing_rom(
    platform: Platform,
    parsed: ParsedRomFiles,
    fs_name: str,
    shared_fs_names: frozenset[str],
) -> Rom | None:
    """Find the missing entry that a discovered file was moved or renamed from.

    Args:
        shared_fs_names: Filenames that several discovered files on the platform use.

    Returns:
        The single matching entry, or None when there is no unambiguous one.
    """
    return db_rom_handler.get_matching_missing_rom(
        platform_id=platform.id,
        crc_hash=parsed.crc_hash,
        md5_hash=parsed.md5_hash,
        sha1_hash=parsed.sha1_hash,
        title_id=parsed.identity.title_id,
        header_title=_header_title(parsed.identity.title_id, parsed.rom_files),
        title_id_is_shared=platform.slug in SHARED_TITLE_ID_PLATFORM_SLUGS,
        # A filename that several discovered files use identifies none of them.
        fs_name=None if fs_name in shared_fs_names else fs_name,
    )


def matched_identity(platform: Platform, match: Rom, parsed: ParsedRomFiles) -> str:
    """Name the identity `get_matching_missing_rom` matched, checked in its order."""
    hashes = (parsed.crc_hash, parsed.md5_hash, parsed.sha1_hash)
    if all(hashes) and (match.crc_hash, match.md5_hash, match.sha1_hash) == hashes:
        return "file hash"
    title_id = parsed.identity.title_id
    if not title_id or match.title_id != title_id:
        return "filename"
    if platform.slug not in SHARED_TITLE_ID_PLATFORM_SLUGS:
        return "title id"
    header_title = _header_title(title_id, parsed.rom_files)
    stored_files = db_rom_handler.rom_files_for_rom_id(match.id)
    if header_title and header_title == _header_title(title_id, stored_files):
        return "title id"
    return "filename"
